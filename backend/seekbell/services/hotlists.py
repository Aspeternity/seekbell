"""Bounded hotlists kept warm only while someone views them; snapshots survive restart."""

import asyncio
import copy
import functools
import hashlib
import json
import logging
import math
import time
from contextlib import asynccontextmanager, suppress

import httpx
from sqlalchemy.orm import Session

from seekbell.collectors.base import (
    ENGINE_CONFIG_BLOCKED_CODES,
    ENGINE_HTTPX,
    FetchRequest,
)
from seekbell.collectors.http import SOURCE_TIMEOUT, public_client
from seekbell.collectors.httpx_engine import HttpxEngine
from seekbell.collectors.manager import CollectionEngineManager, EngineSnapshot, snapshot_engine
from seekbell.db.models import (
    HotlistRuntimeState,
    HotlistSnapshot,
    Source,
    SourceState,
    Website,
    WebsiteInstallation,
)
from seekbell.db.transactions import database_call, write_session
from seekbell.domain.errors import SourceDeferred, SourceFailure
from seekbell.services.collectors import resolve_hotlist_engine, website_engine_settings
from seekbell.services.hotlist_settings import configuration
from seekbell.services.request_budget import (
    clear_resolved_hotlist_retry_after,
    record_hotlist_retry_after,
    request_state,
)
from seekbell.services.runtime_state import hotlist_cycle_matches, is_hotlist_cycle_current
from seekbell.sites.hotlists import HOTLIST_SOURCES, number, text
from seekbell.sites.registry import BUILTIN_ADAPTERS

MAX_BYTES = 1024 * 1024
logger = logging.getLogger(__name__)
WAITING_CODES = ("source_busy", "source_cooldown", "collection_priority", "browser_busy")
EXPOSED_FAILURE_CODES = frozenset(
    {
        "http_403",
        "http_429",
        "access_challenge",
        "engine_disabled",
        "engine_not_configured",
        "engine_unavailable",
        "engine_unreachable",
        "cdp_connect_failed",
        "browser_busy",
        "license_concurrency_limit",
        "page_load_timeout",
        "engine_response_error",
        "response_too_large",
        "unexpected_content_type",
        "invalid_json",
    }
)
# Keep every visible list warm while viewed and for this long after the last viewer left.
VIEW_GRACE = 900
WARM_TICK = 60
# A recent list stays quiet through a failed refresh; only a list this many intervals
# old says so, which keeps a passing challenge out of a normal view.
QUIET_INTERVALS = 2
# Optional spacing window for any HotlistSource that explicitly opts into staggered periods.
STAGGER = 60


class HotlistService:
    def __init__(
        self,
        *,
        transport=None,
        clock=time.time,
        engine=None,
        request_budget=None,
        collection_active=None,
        engine_manager: CollectionEngineManager | None = None,
    ):
        self.clock, self.engine, self.request_budget = clock, engine, request_budget
        self.collection_active = collection_active or (lambda: False)
        self.client = public_client(
            transport=transport,
            timeout=SOURCE_TIMEOUT,
            limits=httpx.Limits(max_connections=3),
            headers={
                "Accept-Encoding": "identity",
                "User-Agent": "SeekBell/0.1",
            },
        )
        self._httpx_engine = HttpxEngine(client=self.client, owns_client=False, clock=clock)
        self.engine_manager = engine_manager
        self.cache, self.states, self.pending, self.started = {}, {}, {}, {}
        self.pending_generations: dict[tuple, int] = {}
        self.cache_generations: dict[tuple, int] = {}
        self.loaded = set()
        self.loaded_generations: dict[tuple, int] = {}
        self.started_generations: dict[tuple, int] = {}
        self.site_generations: dict[str, int] = {}
        self._applied_reset_generations: dict[str, int] = {}
        self._applied_purge_generations: dict[str, int] = {}
        self._cache_epoch: dict[str, int] = {}
        self.closed = False
        # [(website_id, periods)] in warm order; the application binds it to the database.
        self.catalog = list
        self.viewed_at = None
        self.warmer = None
        self.wait_seconds = 25
        self.changed, self.nudge = asyncio.Event(), asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """Bind the owning event loop so sync worker threads can wake safely."""
        self._loop = loop

    def _capture_loop(self) -> None:
        if self._loop is None:
            with suppress(RuntimeError):
                self._loop = asyncio.get_running_loop()

    def _notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def _wake_on_loop(self, nudge: bool = False) -> None:
        if nudge:
            self.nudge.set()
        self._notify()

    def wake(self, *, nudge: bool = False):
        """Release waiting board reads safely from either the event loop or a worker thread."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (self._loop is None or running is self._loop):
            self._loop = running
            self._wake_on_loop(nudge)
            return
        if self._loop is not None and not self._loop.is_closed():
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._wake_on_loop, nudge)
            return
        # Fallback for unit tests calling wake() before any loop has run.
        self._wake_on_loop(nudge)

    def _purge_site_entries(self, website_id: str, *, max_generation: int | None) -> bool:
        """Purge stale cache/loaded/started/state entries at or below `max_generation`."""
        purged = False
        for key, st in list(self.states.items()):
            if key[0] != website_id:
                continue
            st_gen = int(st.get("state_generation", 1))
            if max_generation is None or st_gen <= max_generation:
                del self.states[key]
                purged = True
        for key in [k for k in self.cache if k[0] == website_id]:
            cache_gen = self.cache_generations.get(key, 1)
            if max_generation is None or cache_gen <= max_generation:
                del self.cache[key]
                self.cache_generations.pop(key, None)
                purged = True
        for key in [k for k in self.loaded if k[0] == website_id]:
            loaded_gen = self.loaded_generations.get(key, 1)
            if max_generation is None or loaded_gen <= max_generation:
                self.loaded.discard(key)
                self.loaded_generations.pop(key, None)
                purged = True
        for key in [k for k in self.started if k[0] == website_id]:
            started_gen = self.started_generations.get(key, 1)
            if max_generation is None or started_gen <= max_generation:
                del self.started[key]
                self.started_generations.pop(key, None)
                purged = True
        return purged

    def _reset_site_on_loop(
        self,
        website_id: str,
        *,
        state_generation: int | None = None,
        clear_cache: bool = False,
        nudge: bool = True,
    ) -> list[asyncio.Task]:
        prev_gen = self.site_generations.get(website_id, 1)
        cancelled: list[asyncio.Task] = []

        if state_generation is not None:
            target_gen = int(state_generation)
            if target_gen < prev_gen:
                # Out-of-order stale callback: never downgrade generation or cancel newer work,
                # but still honor Option B full-removal cleanup for stale <= target_gen entries
                # so concurrent re-add cannot leave deleted pre-removal cache behind.
                for key, task in list(self.pending.items()):
                    if key[0] != website_id:
                        continue
                    task_gen = self.pending_generations.get(key, 1)
                    if task_gen < target_gen or (clear_cache and task_gen <= target_gen):
                        task.cancel()
                        cancelled.append(task)
                        del self.pending[key]
                        self.pending_generations.pop(key, None)
                if clear_cache and self._applied_purge_generations.get(website_id, 0) < target_gen:
                    self._applied_purge_generations[website_id] = target_gen
                    purged = self._purge_site_entries(website_id, max_generation=target_gen)
                    if purged or cancelled:
                        self._wake_on_loop(nudge=nudge)
                return cancelled

            already_reset = self._applied_reset_generations.get(website_id, 0) >= target_gen
            already_purged = (not clear_cache) or (
                self._applied_purge_generations.get(website_id, 0) >= target_gen
            )
            if target_gen == prev_gen and already_reset and already_purged:
                # Duplicate idempotent callback for an already-applied persisted generation.
                self._wake_on_loop(nudge=nudge)
                return cancelled

            next_gen = target_gen
            self.site_generations[website_id] = next_gen
            self._applied_reset_generations[website_id] = max(
                self._applied_reset_generations.get(website_id, 0), next_gen
            )
            if clear_cache:
                self._applied_purge_generations[website_id] = max(
                    self._applied_purge_generations.get(website_id, 0), next_gen
                )
                self._cache_epoch[website_id] = self._cache_epoch.get(website_id, 0) + 1

            for key, task in list(self.pending.items()):
                if key[0] != website_id:
                    continue
                task_gen = self.pending_generations.get(key, 1)
                if task_gen < next_gen or (clear_cache and task_gen <= next_gen):
                    task.cancel()
                    cancelled.append(task)
                    del self.pending[key]
                    self.pending_generations.pop(key, None)

            if clear_cache:
                self._purge_site_entries(website_id, max_generation=next_gen)
            else:
                for key, st in list(self.states.items()):
                    if key[0] != website_id:
                        continue
                    st_gen = int(st.get("state_generation", 1))
                    if st_gen < next_gen:
                        st.update(
                            next_attempt_at=0,
                            failures=0,
                            error_code=None,
                            config_blocked_code=None,
                            deferred=False,
                            last_engine_id=None,
                            engine_id=None,
                            http_status=None,
                            duration_ms=None,
                            connect_ms=None,
                            page_ms=None,
                            item_count=None,
                            state_generation=next_gen,
                            pending_verify=True,
                        )
            self._wake_on_loop(nudge=nudge)
            return cancelled

        # Fallback for in-memory-only unit tests without persisted DB generations.
        next_gen = prev_gen + 1
        self.site_generations[website_id] = next_gen
        if clear_cache:
            self._cache_epoch[website_id] = self._cache_epoch.get(website_id, 0) + 1
        for key, task in list(self.pending.items()):
            if key[0] == website_id:
                task.cancel()
                cancelled.append(task)
                del self.pending[key]
                self.pending_generations.pop(key, None)
        if clear_cache:
            self._purge_site_entries(website_id, max_generation=None)
        else:
            for key, st in list(self.states.items()):
                if key[0] != website_id:
                    continue
                st.update(
                    next_attempt_at=0,
                    failures=0,
                    error_code=None,
                    config_blocked_code=None,
                    deferred=False,
                    last_engine_id=None,
                    engine_id=None,
                    http_status=None,
                    duration_ms=None,
                    connect_ms=None,
                    page_ms=None,
                    item_count=None,
                    state_generation=next_gen,
                    pending_verify=True,
                )
        self._wake_on_loop(nudge=nudge)
        return cancelled

    def reset_site(
        self,
        website_id: str,
        *,
        state_generation: int | None = None,
        clear_cache: bool = False,
        nudge: bool = True,
    ) -> None:
        """Reset in-memory hotlist state for one website safely from loop or worker thread."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (self._loop is None or running is self._loop):
            self._loop = running
            self._reset_site_on_loop(
                website_id,
                state_generation=state_generation,
                clear_cache=clear_cache,
                nudge=nudge,
            )
            return
        if self._loop is not None and not self._loop.is_closed():
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(
                    functools.partial(
                        self._reset_site_on_loop,
                        website_id,
                        state_generation=state_generation,
                        clear_cache=clear_cache,
                        nudge=nudge,
                    )
                )
            return
        self._reset_site_on_loop(
            website_id,
            state_generation=state_generation,
            clear_cache=clear_cache,
            nudge=nudge,
        )

    async def reset_site_async(
        self,
        website_id: str,
        *,
        state_generation: int | None = None,
        clear_cache: bool = False,
        nudge: bool = True,
    ) -> None:
        """Async reset that also awaits cancellation of in-flight refresh tasks for this site."""
        self._capture_loop()
        cancelled = self._reset_site_on_loop(
            website_id,
            state_generation=state_generation,
            clear_cache=clear_cache,
            nudge=nudge,
        )
        if cancelled:
            with suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*cancelled, return_exceptions=True), timeout=2.0
                )

    async def aclose(self):
        self.closed = True
        self._notify()
        tasks = [*self.pending.values(), *([self.warmer] if self.warmer else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.aclose()

    @asynccontextmanager
    async def _budget(
        self,
        website_id,
        *,
        manual=False,
        timeout=None,
        timeout_error_code="timeout",
        engine_id=None,
        is_current=None,
    ):
        if self.request_budget is None:
            if timeout is None:
                yield
            else:
                async with asyncio.timeout(timeout):
                    yield
        else:
            async with self.request_budget.request(
                website_id,
                manual=manual,
                auxiliary=True,
                timeout=timeout,
                timeout_error_code=timeout_error_code,
                engine_id=engine_id,
                is_current=is_current,
            ):
                yield

    def _load(self, key):
        with Session(self.engine) as session:
            row = session.get(HotlistSnapshot, key)
            if row is None:
                return None
            fetched, updated = number(row.fetched_at), number(row.source_updated_at)
            now = self.clock()
            max_age = HOTLIST_SOURCES[key[0]].snapshot_max_age(key[2])
            if (
                fetched is None
                or not now - max_age <= fetched <= now + 300
                or (updated is not None and updated > now + 300)
                or (key[0] != "linuxdo" and not updated)
                or not isinstance(row.items, list)
                or len(row.items) > 100
            ):
                return None
            items, seen = [], set()
            for entry in row.items:
                if not isinstance(entry, dict):
                    return None
                identifier = entry.get("id")
                title = text(entry.get("title"), 1000)
                rank = entry.get("rank")
                if (
                    not isinstance(identifier, str)
                    or not identifier.isascii()
                    or not identifier.isdigit()
                    or not 1 <= len(identifier) <= 20
                    or int(identifier) < 1
                    or identifier in seen
                    or not title
                    or type(rank) is not int
                    or not 1 <= rank <= 500
                ):
                    return None
                seen.add(identifier)
                items.append(
                    {
                        "id": identifier,
                        "rank": rank,
                        "title": title,
                        "url": BUILTIN_ADAPTERS[key[0]].canonical_url(identifier),
                        "author": text(entry.get("author"), 100),
                        "category": text(entry.get("category"), 80),
                        "views": number(entry.get("views")),
                        "comments": number(entry.get("comments")),
                    }
                )
            return {
                "fetched_at": fetched,
                "source_updated_at": updated,
                "engine_id": row.engine_id or ENGINE_HTTPX,
                "items": items,
            }

    def _save(
        self,
        key,
        snapshot,
        *,
        expected_generation: int | None = None,
        expected_engine_id: str | None = None,
        require_installed: bool = False,
    ) -> bool:
        with write_session(self.engine) as session:
            if expected_generation is not None:
                if require_installed and session.get(WebsiteInstallation, key[0]) is None:
                    return False
                rt = session.get(HotlistRuntimeState, key[0])
                current_gen = int(rt.state_generation or 1) if rt is not None else 1
                if current_gen != expected_generation:
                    return False
                if expected_engine_id is not None:
                    _, effective_id = resolve_hotlist_engine(session, key[0])
                    if effective_id != expected_engine_id:
                        return False
            row = session.get(HotlistSnapshot, key)
            if row is None:
                row = HotlistSnapshot(website_id=key[0], provider_id=key[1], period=key[2])
                session.add(row)
            row.fetched_at = snapshot["fetched_at"]
            row.source_updated_at = snapshot["source_updated_at"]
            row.engine_id = snapshot.get("engine_id") or ENGINE_HTTPX
            row.items = snapshot["items"]
            if key[0] != "linuxdo":
                clear_resolved_hotlist_retry_after(
                    session, key[0], at=float(snapshot["fetched_at"])
                )
            return True

    async def _fetch(
        self,
        source,
        period,
        engine_snap: EngineSnapshot,
        *,
        manual: bool = False,
        purpose: str = "hotlist",
        is_current=None,
    ):
        accept = (
            "application/rss+xml, application/xml, text/xml"
            if source.format == "rss"
            else "application/json"
        )
        request = FetchRequest(
            url=source.endpoints[period],
            expected_format=source.format,
            website_id=source.website_id,
            accept=accept,
            max_bytes=MAX_BYTES,
            purpose=purpose,
        )
        if engine_snap.engine_id == ENGINE_HTTPX:
            timeout = self._httpx_engine.total_timeout(None)
        elif self.engine_manager is not None:
            timeout = self.engine_manager.total_timeout(engine_snap.engine_id, engine_snap.config)
        else:
            raise SourceFailure("engine_unavailable", engine=engine_snap.engine_id, duration_ms=0)
        async with self._budget(
            source.website_id,
            manual=manual,
            timeout=timeout,
            timeout_error_code=(
                "timeout" if engine_snap.engine_id == ENGINE_HTTPX else "page_load_timeout"
            ),
            engine_id=engine_snap.engine_id,
            is_current=is_current,
        ):
            if engine_snap.engine_id == ENGINE_HTTPX:
                return await self._httpx_engine.fetch(request)
            return await self.engine_manager.fetch(
                engine_snap.engine_id,
                request,
                snapshot=engine_snap,
            )

    def _generation_is_current(
        self,
        website_id: str,
        expected_gen: int,
        expected_engine: str,
        *,
        require_installed: bool = False,
    ):
        if self.site_generations.get(website_id, 1) != expected_gen:
            return False
        if self.engine is None:
            return True
        return is_hotlist_cycle_current(
            self.engine,
            website_id,
            expected_generation=expected_gen,
            expected_engine_id=expected_engine,
            require_installed=require_installed,
        )

    async def _refresh(
        self,
        source,
        period,
        key,
        state,
        engine_snap: EngineSnapshot,
        expected_generation: int,
        *,
        require_installed: bool = False,
    ):
        retry_after = None
        code = "source_unavailable"
        engine_id = engine_snap.engine_id
        http_status = duration_ms = connect_ms = page_ms = None

        def _check_current() -> bool:
            return self._generation_is_current(
                source.website_id,
                expected_generation,
                engine_snap.engine_id,
                require_installed=require_installed,
            )

        def _check_current_session(session: Session) -> bool:
            if self.site_generations.get(source.website_id, 1) != expected_generation:
                return False
            return hotlist_cycle_matches(
                session,
                source.website_id,
                expected_generation=expected_generation,
                expected_engine_id=engine_snap.engine_id,
                require_installed=require_installed,
            )

        try:
            result = await self._fetch(
                source, period, engine_snap, is_current=_check_current_session
            )
            engine_id = result.engine
            http_status = result.status_code
            duration_ms = result.duration_ms
            connect_ms = result.connect_ms
            page_ms = result.page_ms
            try:
                snapshot = await asyncio.to_thread(source.parse, result.body, self.clock())
            except json.JSONDecodeError:
                raise SourceFailure(
                    "invalid_json",
                    engine=engine_id,
                    http_status=http_status,
                    duration_ms=duration_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                ) from None
            if not await database_call(_check_current):
                return
            old = self.cache.get(key)
            updated = snapshot["source_updated_at"]
            if (
                old
                and updated is not None
                and old["source_updated_at"] is not None
                and updated < old["source_updated_at"]
            ):
                raise ValueError("invalid_snapshot")
            snapshot["engine_id"] = engine_id
            if self.engine is not None:
                saved = await database_call(
                    self._save,
                    key,
                    snapshot,
                    expected_generation=expected_generation,
                    expected_engine_id=engine_snap.engine_id,
                    require_installed=require_installed,
                )
                if not saved:
                    return
            if self.site_generations.get(source.website_id, 1) != expected_generation:
                return
            if self.states.get(key) is not state:
                return
            self.cache[key] = snapshot
            self.cache_generations[key] = expected_generation
            self.loaded.add(key)
            self.loaded_generations[key] = expected_generation
            state.update(
                next_attempt_at=0,
                failures=0,
                error_code=None,
                deferred=False,
                engine_id=engine_id,
                last_engine_id=engine_id,
                http_status=http_status,
                duration_ms=duration_ms,
                connect_ms=connect_ms,
                page_ms=page_ms,
                item_count=len(snapshot["items"]),
                state_generation=expected_generation,
                pending_verify=False,
            )
            return
        except SourceDeferred as error:
            if not await database_call(_check_current):
                return
            state.update(
                next_attempt_at=error.next_attempt_at,
                error_code=error.code,
                deferred=True,
                engine_id=engine_id,
                last_engine_id=engine_id,
            )
            return
        except SourceFailure as error:
            retry_after = error.retry_after
            engine_id = error.engine or engine_id
            http_status = error.http_status
            duration_ms = error.duration_ms
            connect_ms = error.connect_ms
            page_ms = error.page_ms
            if error.code == "browser_busy":
                if not await database_call(_check_current):
                    return
                # Concurrency contention defers cleanly without counting as a failure.
                state.update(
                    next_attempt_at=max(state["next_attempt_at"], self.clock() + 5),
                    error_code="browser_busy",
                    deferred=True,
                    engine_id=engine_id,
                    last_engine_id=engine_id,
                    http_status=None,
                    duration_ms=duration_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                )
                return
            if error.code in EXPOSED_FAILURE_CODES:
                code = error.code
        except TimeoutError:
            code = "source_unavailable" if engine_id == ENGINE_HTTPX else "page_load_timeout"
        except (httpx.HTTPError, ValueError, OverflowError):
            pass
        if retry_after and source.website_id != "linuxdo" and self.engine is not None:
            await database_call(
                self._persist_hotlist_retry_after,
                source.website_id,
                retry_after,
                self.clock(),
                code,
            )
        if not await database_call(_check_current):
            return
        state["deferred"] = False
        state["failures"] = min(6, state["failures"] + 1)
        state["error_code"] = code
        state["engine_id"] = engine_id
        state["last_engine_id"] = engine_id
        state["http_status"] = http_status
        state["duration_ms"] = duration_ms
        state["connect_ms"] = connect_ms
        state["page_ms"] = page_ms
        state["state_generation"] = expected_generation
        state["pending_verify"] = False
        logger.warning(
            "Hotlist refresh failed: website=%s period=%s code=%s engine=%s",
            source.website_id,
            period,
            code,
            engine_id,
        )
        state["next_attempt_at"] = self.clock() + max(
            min(300 if source.website_id == "linuxdo" else 600, 30 * 2 ** (state["failures"] - 1)),
            min(86400, retry_after or 0),
        )
        if self.request_budget is not None or self.engine is not None:
            until, _ = await database_call(self._view_budget, source.website_id)
            state["next_attempt_at"] = max(state["next_attempt_at"], until)

    def _persist_hotlist_retry_after(self, website_id, retry_after, now, code):
        if self.engine is None:
            return
        with write_session(self.engine) as session:
            record_hotlist_retry_after(session, website_id, retry_after, at=now, code=code)

    def _view_budget(self, website_id):
        if self.request_budget is not None:
            try:
                return self.request_budget.view(website_id, auxiliary=True)
            except TypeError:
                return self.request_budget.view(website_id)
        if self.engine is not None:
            with Session(self.engine) as session:
                return request_state(session, website_id, self.clock(), auxiliary=True)
        return 0.0, None

    def _finished(self, key, task):
        if self.pending.get(key) is task:
            del self.pending[key]
            self.pending_generations.pop(key, None)
        if not task.cancelled():
            task.exception()
        self._notify()

    def _policy(self, website_id, period, collection_active):
        source = HOTLIST_SOURCES[website_id]
        interval, collection_at = source.recommended_interval(period), math.inf
        engine_snap = EngineSnapshot(
            engine_id=ENGINE_HTTPX, enabled=True, config={}, available=True
        )
        persisted_gen = self.site_generations.get(website_id, 1)
        reset_at = None
        installed = False
        if self.engine is not None:
            with Session(self.engine) as session:
                _, effective_engine_id = resolve_hotlist_engine(session, website_id)
                engine_snap = snapshot_engine(session, effective_engine_id)
                rt = session.get(HotlistRuntimeState, website_id)
                persisted_gen = int(rt.state_generation or 1) if rt is not None else 1
                reset_at = rt.state_reset_at if rt is not None else None
                installation = session.get(WebsiteInstallation, website_id)
                installed = installation is not None
                if installation is not None:
                    policy = configuration(website_id, installation.hotlist_settings)
                    interval = next(
                        row["interval_seconds"] for row in policy["periods"] if row["id"] == period
                    )
                    if collection_active and website_id == "linuxdo":
                        rss = session.get(Source, BUILTIN_ADAPTERS[website_id].source_id)
                        state = session.get(SourceState, rss.id)
                        website = session.get(Website, website_id)
                        rss_engine_id, _ = website_engine_settings(session, website_id)
                        rss_snap = snapshot_engine(session, rss_engine_id)
                        # Only defer hotlists for RSS collection when RSS can actually run.
                        if rss.enabled and website.enabled and rss_snap.available:
                            collection_at = state.next_attempt_at
        return interval, collection_at, engine_snap, persisted_gen, reset_at, installed

    async def _prepare(self, website_id, period, collection_active=False):
        if self.closed:
            raise RuntimeError("Hotlist service is closed")
        self._capture_loop()
        source = HOTLIST_SOURCES[website_id]
        key = website_id, source.provider_id, period
        (
            interval,
            collection_at,
            engine_snap,
            persisted_gen,
            reset_at,
            installed,
        ) = await database_call(self._policy, website_id, period, collection_active)
        if self.engine is not None:
            # Persisted DB generation is authoritative; guard only against a stale _policy read
            # finishing behind a newer already-applied reset callback.
            applied_gen = self._applied_reset_generations.get(website_id, 0)
            if persisted_gen >= applied_gen:
                self.site_generations[website_id] = persisted_gen
                current_gen = persisted_gen
            else:
                current_gen = self.site_generations.get(website_id, applied_gen)
        else:
            current_gen = self.site_generations.get(website_id, 1)

        if self.engine is not None and key not in self.loaded:
            load_epoch = self._cache_epoch.get(website_id, 0)
            load_gen = current_gen
            stored = await database_call(self._load, key)
            # Only commit loaded snapshot if no concurrent purge or generation advance occurred.
            if (
                self._cache_epoch.get(website_id, 0) == load_epoch
                and self.site_generations.get(website_id, 1) == load_gen
            ):
                self.loaded.add(key)
                self.loaded_generations[key] = load_gen
                if stored and key not in self.cache:
                    self.cache[key] = stored
                    self.cache_generations[key] = load_gen
        if self.closed:
            raise RuntimeError("Hotlist service is closed")
        oldest = self.clock() - source.snapshot_max_age(period)
        if key in self.cache and self.cache[key]["fetched_at"] < oldest:
            del self.cache[key]
            self.cache_generations.pop(key, None)

        # Re-read authoritative in-memory generation after any await points above.
        current_gen = self.site_generations.get(website_id, current_gen)
        cached_fetched = self.cache[key]["fetched_at"] if key in self.cache else None
        initial_pending_verify = bool(
            reset_at is not None and (cached_fetched is None or cached_fetched < reset_at)
        )
        state = self.states.setdefault(
            key,
            {
                "next_attempt_at": 0,
                "failures": 0,
                "error_code": None,
                "config_blocked_code": None,
                "deferred": False,
                "configured_engine_id": engine_snap.engine_id,
                "last_engine_id": None,
                "engine_id": None,
                "http_status": None,
                "duration_ms": None,
                "connect_ms": None,
                "page_ms": None,
                "item_count": None,
                "state_generation": current_gen,
                "pending_verify": initial_pending_verify,
            },
        )
        if state.get("state_generation", 1) < current_gen:
            state.update(
                next_attempt_at=0,
                failures=0,
                error_code=None,
                config_blocked_code=None,
                deferred=False,
                last_engine_id=None,
                engine_id=None,
                http_status=None,
                duration_ms=None,
                connect_ms=None,
                page_ms=None,
                item_count=None,
                state_generation=current_gen,
                pending_verify=True,
            )
        state["configured_engine_id"] = engine_snap.engine_id
        return source, key, state, interval, collection_at, engine_snap, current_gen, installed

    def _due(self, key, state, interval):
        # Successful freshness and failed-attempt backoff are independent. When a new cycle
        # awaits first verification (engine switch or manual reset), preserve the old cache
        # for display while scheduling verification as soon as budget/backoff allows.
        if state.get("pending_verify"):
            return state["next_attempt_at"]
        snapshot = self.cache.get(key)
        return max(snapshot["fetched_at"] + interval if snapshot else 0, state["next_attempt_at"])

    async def _stagger(self, website_id, period):
        """When a staggered list may go: once the site's other lists were last requested a
        minute ago and none is due within the next minute, so it never joins their burst."""
        source = HOTLIST_SOURCES[website_id]
        until = 0
        if period in source.staggered:
            for other in source.periods:
                if other not in source.staggered:
                    _, key, state, interval, _, _, _, _ = await self._prepare(website_id, other)
                    until = max(until, self.started.get(key, -STAGGER) + STAGGER)
                    due = self._due(key, state, interval)
                    if due < self.clock() + STAGGER:
                        until = max(until, due + STAGGER, self.clock() + STAGGER)
        return until

    async def _ensure(self, website_id, period, stagger=False):
        """Start the shared refresh when this list is due and returns (key, interval, task,
        paced); paced is when a staggered list may go, leaving its state and the board
        untouched. Automatic refreshes stagger; an explicit single read does not.
        """
        (
            source,
            key,
            state,
            interval,
            collection_at,
            engine_snap,
            current_gen,
            installed,
        ) = await self._prepare(website_id, period, self.collection_active())
        before = dict(state)
        ensure_epoch = self._cache_epoch.get(website_id, 0)
        paced = 0
        task = self.pending.get(key)
        if task is None and not engine_snap.available:
            # Track config unavailability separately so existing access backoff & failures survive.
            blocked_code = engine_snap.blocked_code or "engine_unavailable"
            state["config_blocked_code"] = blocked_code
            state["configured_engine_id"] = engine_snap.engine_id
            if state != before:
                self._notify()
            return key, interval, None, 0
        if task is None and state.get("config_blocked_code") is not None:
            # Engine is available again: clear ONLY the config-blocked flag; keep access backoff!
            state["config_blocked_code"] = None
        if task is None and state["deferred"] and self.request_budget is not None:
            if state["error_code"] == "browser_busy":
                if self.clock() >= state["next_attempt_at"]:
                    state.update(next_attempt_at=0, error_code=None, deferred=False)
            else:
                until, code = await database_call(self._view_budget, website_id)
                if until <= self.clock():
                    state.update(next_attempt_at=0, error_code=None, deferred=False)
                else:
                    state.update(next_attempt_at=until, error_code=code or "source_cooldown")
            task = self.pending.get(key)
        elif (
            task is None
            and state["deferred"]
            and state["error_code"] == "browser_busy"
            and self.clock() >= state["next_attempt_at"]
        ):
            state.update(next_attempt_at=0, error_code=None, deferred=False)
        if task is None and self.clock() >= self._due(key, state, interval):
            until, code = 0, None
            paced = await self._stagger(website_id, period) if stagger else 0
            if self.request_budget is not None or self.engine is not None:
                until, code = await database_call(self._view_budget, website_id)
                if (
                    website_id == "linuxdo"
                    and self.request_budget is not None
                    and self.request_budget.lock.locked()
                ):
                    until = max(until, self.clock() + 2)
                    code = code or "source_busy"
            task = self.pending.get(key)
            # Budget/database reads may yield until another reader has already
            # completed a refresh or a concurrent reset/purge occurred.
            still_valid = (
                self._cache_epoch.get(website_id, 0) == ensure_epoch
                and self.site_generations.get(website_id, 1) == current_gen
                and self.states.get(key) is state
            )
            if still_valid and task is None and self.clock() >= self._due(key, state, interval):
                if paced > self.clock():
                    pass
                elif until > self.clock():
                    state.update(
                        next_attempt_at=until, error_code=code or "source_cooldown", deferred=True
                    )
                elif collection_at <= self.clock() + 2:
                    state.update(
                        next_attempt_at=self.clock() + 2,
                        error_code="collection_priority",
                        deferred=True,
                    )
                else:
                    task = asyncio.create_task(
                        self._refresh(
                            source,
                            period,
                            key,
                            state,
                            engine_snap,
                            current_gen,
                            require_installed=installed,
                        )
                    )
                    self.pending[key], self.started[key] = task, self.clock()
                    self.pending_generations[key] = current_gen
                    self.started_generations[key] = current_gen
                    task.add_done_callback(lambda finished: self._finished(key, finished))
                    self._notify()
        if state != before:
            self._notify()
        return key, interval, task, paced

    def _render(self, website_id, period, key, interval):
        source, state, snapshot = HOTLIST_SOURCES[website_id], self.states[key], self.cache.get(key)
        task = self.pending.get(key)
        blocked_code = state.get("config_blocked_code") or (
            state["error_code"] if state["error_code"] in ENGINE_CONFIG_BLOCKED_CODES else None
        )
        effective_code = blocked_code or state["error_code"]
        quiet = (
            not blocked_code
            and snapshot
            and self.clock() <= snapshot["fetched_at"] + QUIET_INTERVALS * interval
        )
        snapshot_engine = snapshot.get("engine_id") if snapshot else None
        configured_engine = state.get("configured_engine_id") or ENGINE_HTTPX
        last_engine = state.get("last_engine_id")
        return {
            **source.metadata(),
            "period": period,
            "status": "stale"
            if blocked_code and snapshot
            else "unavailable"
            if blocked_code
            else "ready"
            if quiet
            else "waiting"
            if state["deferred"] or effective_code in WAITING_CODES
            else "stale"
            if snapshot and effective_code
            else "ready"
            if snapshot
            else "unavailable",
            "refreshing": task is not None and not task.done(),
            "error_code": None if quiet else effective_code,
            "engine_id": snapshot_engine or last_engine or configured_engine,
            "configured_engine_id": configured_engine,
            "last_engine_id": last_engine,
            "snapshot_engine_id": snapshot_engine,
            "next_attempt_at": self._due(key, state, interval),
            "refresh_interval": interval,
            "source_updated_at": snapshot["source_updated_at"] if snapshot else None,
            "fetched_at": snapshot["fetched_at"] if snapshot else None,
            "items": copy.deepcopy(snapshot["items"]) if snapshot else [],
        }

    def observation(self):
        """Raw refresh state for the status page; never starts a refresh or warming."""
        return {
            "viewing": self.viewed_at is not None and self.clock() <= self.viewed_at + VIEW_GRACE,
            "lists": {
                key: {
                    **state,
                    "refreshing": key in self.pending and not self.pending[key].done(),
                }
                for key, state in self.states.items()
            },
        }

    async def get(self, website_id, period):
        """One list; a cold read waits for its first fetch. Does not start warming."""
        key, interval, task, _ = await self._ensure(website_id, period)
        if key not in self.cache and task is not None:
            await asyncio.shield(task)
        return self._render(website_id, period, key, interval)

    async def _warm_site(self, website_id, periods):
        # One list at a time per site, so a shared request budget is never contended.
        wake = []
        for period in periods:
            key, interval, task, paced = await self._ensure(website_id, period, stagger=True)
            if task is not None:
                await asyncio.shield(task)
            wake.append((key, interval, paced))
        return min(
            max(
                self._due(key, self.states[key], interval) if key in self.states else self.clock(),
                paced,
            )
            for key, interval, paced in wake
        )

    async def warm_once(self):
        """Refresh due visible lists; returns when to look again, or None to stop."""
        if self.closed or self.viewed_at is None:
            return None
        until = self.viewed_at + VIEW_GRACE
        catalog = await database_call(self.catalog)
        if not catalog or self.clock() > until:
            return None
        return min(
            until,
            *await asyncio.gather(*(self._warm_site(site, periods) for site, periods in catalog)),
        )

    async def _warm(self):
        try:
            while True:
                # Cleared before the pass, so a viewer arriving mid-pass triggers another.
                self.nudge.clear()
                if (wake := await self.warm_once()) is None:
                    break
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        self.nudge.wait(), min(WARM_TICK, max(1, wake - self.clock()))
                    )
        except Exception as error:
            # The next viewer restarts warming; reads keep serving stored snapshots.
            if not self.closed:
                logger.warning("Hotlist warming stopped: %s", type(error).__name__)

    def touch(self, nudge=False):
        """A viewer read extends the grace period; a fresh view also checks due lists now.

        Continuing long polls never nudge: a change would answer the poll and its
        follow-up would start another pass, turning moving retry times into a loop.
        """
        self._capture_loop()
        self.viewed_at = self.clock()
        if self.warmer is None or self.warmer.done():
            self.warmer = asyncio.create_task(self._warm())
        elif nudge:
            self.nudge.set()

    async def _board(self):
        lists = []
        for website_id, periods in await database_call(self.catalog):
            for period in periods:
                _, key, _, interval, _, _, _, _ = await self._prepare(website_id, period)
                lists.append(self._render(website_id, period, key, interval))
        tag = hashlib.sha256(json.dumps(lists, sort_keys=True).encode()).hexdigest()[:32]
        return {"tag": tag, "lists": lists}

    async def board(self, after=None, stop=lambda: False):
        """Every visible list; with the caller's tag, wait until something changes."""
        self.touch(nudge=after is None)
        if after is None:
            # The selected list leads the catalog: start it now so the reply shows it.
            catalog = await database_call(self.catalog)
            if catalog:
                await self._ensure(catalog[0][0], catalog[0][1][0], stagger=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait_seconds
        while True:
            changed = self.changed
            board = await self._board()
            if board["tag"] != after or stop() or loop.time() >= deadline:
                return board
            with suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), deadline - loop.time())
            if self.closed:
                raise RuntimeError("Hotlist service is closed")
