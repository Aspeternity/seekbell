"""Own the single-process background actors and stop them before closing resources."""

import asyncio
import logging
import time

import httpx

from seekbell.collectors.http import SOURCE_TOTAL_TIMEOUT, public_client
from seekbell.collectors.httpx_engine import HttpxEngine
from seekbell.collectors.manager import CollectionEngineManager
from seekbell.collectors.rss import RssCollector
from seekbell.db.models import Administrator
from seekbell.db.transactions import database_call, write_session
from seekbell.services.alerts import AlertWorker, observe
from seekbell.services.collection import SourceRunner
from seekbell.services.crash_records import describe
from seekbell.services.delivery import DeliveryWorker
from seekbell.services.disk import DiskWatch
from seekbell.services.request_budget import WebsiteRequestBudget
from seekbell.services.retention import HistoryRetention
from seekbell.services.source_probe import ProbeConflict, check
from seekbell.services.stalls import LOOP_STALL_SECONDS, STALL_GRACE_SECONDS, StallWatch
from seekbell.sites.registry import BUILTIN_ADAPTERS

logger = logging.getLogger(__name__)


class Runtime:
    def __init__(
        self,
        engine,
        notifiers,
        *,
        http_transport=None,
        tick=1,
        # With uvicorn's 3 s for open requests, a stop fits Docker's default 10 s.
        shutdown_grace=5,
        collector_timeout=SOURCE_TOTAL_TIMEOUT,
        request_budget=None,
        stall_check=15,
        engine_manager: CollectionEngineManager | None = None,
    ):
        self.client = public_client(
            transport=http_transport,
            limits=httpx.Limits(
                max_connections=len(BUILTIN_ADAPTERS),
                max_keepalive_connections=len(BUILTIN_ADAPTERS),
            ),
        )
        httpx_engine = HttpxEngine(client=self.client, owns_client=False)
        if engine_manager is None:
            self.engine_manager = CollectionEngineManager(httpx_engine=httpx_engine)
            self._owns_engine_manager = True
        else:
            # Share external engines (concurrency gates & Playwright driver) with HotlistService,
            # while keeping this Runtime's dedicated HTTPX client/transport intact.
            self.engine_manager = engine_manager
            self.engine_manager.register(httpx_engine)
            self._owns_engine_manager = False
        self.request_budget = request_budget or WebsiteRequestBudget(engine)
        self.retention = HistoryRetention(engine, tick=tick, disk=DiskWatch(engine))
        self.sources = {
            website_id: SourceRunner(
                engine,
                RssCollector(
                    self.client,
                    request_budget=self.request_budget,
                    website_id=website_id,
                    engine_manager=self.engine_manager,
                ),
                source_id=adapter.source_id,
                managed=True,
                tick=tick,
                fetch_timeout=collector_timeout,
                on_new_content=self.retention.content_added,
            )
            for website_id, adapter in BUILTIN_ADAPTERS.items()
        }
        self.source = self.sources["nodeseek"]
        self.worker = DeliveryWorker(engine, notifiers, managed=True, tick=tick)
        self.alerts = AlertWorker(engine, notifiers, tick=tick)
        self.stalls = StallWatch(engine, self.observation, interval=stall_check)
        self.watch = None
        self.engine = engine
        self.alert_stop = asyncio.Event()
        self.reports = set()
        self.stop = asyncio.Event()
        self.tasks = {}
        self.probes = set()
        self.status = "starting"
        self.code = None
        self.shutdown_grace = shutdown_grace
        self.started_at = None
        self.crash_records = None

    @property
    def active(self):
        return (
            self.status == "running"
            and bool(self.tasks)
            and all(not task.done() for task in self.tasks.values())
        )

    @property
    def healthy(self):
        return self.active

    def snapshot(self):
        return {"active": self.active, "status": self.status, "code": self.code}

    def observation(self):
        """Live actor facts for the status page; reads memory only."""
        runners = {
            "delivery": self.worker,
            "retention": self.retention,
            "alerts": self.alerts,
        }
        loops = {name: runner.last_loop_at for name, runner in runners.items()}
        finished = [source.last_loop_at for source in self.sources.values()]
        loops["collection"] = None if None in finished else min(finished)
        active_collection_budget = max(
            (source.active_timeout for source in self.sources.values()),
            default=0.0,
        )
        collection_stall_after = max(
            LOOP_STALL_SECONDS,
            active_collection_budget + STALL_GRACE_SECONDS,
        )
        return {
            **self.snapshot(),
            "started_at": self.started_at,
            "actors": {
                name: {
                    "alive": not task.done(),
                    "last_loop_at": loops[name],
                    **({"stall_after": collection_stall_after} if name == "collection" else {}),
                }
                for name, task in self.tasks.items()
            },
            "sources": {source.source_id: source.last_loop_at for source in self.sources.values()},
        }

    def _remember_crash(self, name, error):
        if self.crash_records is None:
            return describe(error)
        try:
            return self.crash_records.add(name, error, at=time.time())
        except OSError:
            logger.error("SeekBell crash record could not be saved")
            return describe(error)

    def _failed(self, name, error=None):
        if self.status in ("stopping", "stopped"):
            return
        if self.status != "failed":
            self.status, self.code = "failed", name + "_stopped"
            self.stop.set()
        if name == "alerts":
            self.alert_stop.set()
        task = asyncio.create_task(self._report_failure(name))
        self.reports.add(task)
        task.add_done_callback(self.reports.discard)
        crash = self._remember_crash(name, error)
        # Fixed names and code locations only, never exception text or configuration.
        logger.error(
            "SeekBell background actor stopped: %s exception=%s location=%s",
            name,
            crash["exception"],
            crash["location"],
        )

    async def _report_failure(self, name):
        try:
            await database_call(self._runtime_transition, name, True)
        except Exception:
            logger.error("SeekBell runtime incident could not be persisted")

    def _runtime_transition(self, name, fault):
        with write_session(self.engine) as session:
            # Startup's recovery must not land after a crash's fault: once an actor has
            # failed (status is set before its fault is written) only faults are recorded.
            if not fault and self.status != "running":
                return
            if session.get(Administrator, 1) is not None:
                observe(
                    session,
                    "runtime:" + name,
                    fault,
                    label={
                        "collection": "采集服务",
                        "delivery": "自动投递服务",
                        "retention": "历史清理服务",
                        "alerts": "系统告警服务",
                    }[name],
                    code=name + "_stopped" if fault else None,
                    at=time.time(),
                )

    async def _actor(self, name, run):
        stop = self.alert_stop if name == "alerts" else self.stop
        try:
            await run(stop)
        except asyncio.CancelledError:
            if self.status != "stopping":
                self._failed(name)
        except Exception as error:
            self._failed(name, error)
        finally:
            if not stop.is_set():
                self._failed(name)

    async def collect(self, stop):
        # TaskGroup joins/cancels every source when the actor exits or fails.
        # Expected HTTP/parser failures are handled inside each SourceRunner.
        async with asyncio.TaskGroup() as group:
            for website_id, source in self.sources.items():
                group.create_task(source.run(stop), name="seekbell-source-" + website_id)

    async def start(self):
        if self.tasks:
            raise RuntimeError("Runtime already started")
        self.tasks = {
            name: asyncio.create_task(
                self._actor(name, self.collect if name == "collection" else actor.run),
                name="seekbell-" + name,
            )
            for name, actor in (
                ("collection", self),
                ("delivery", self.worker),
                ("retention", self.retention),
                ("alerts", self.alerts),
            )
        }
        self.status = "running"
        self.started_at = time.time()
        # Not an actor: it watches them, and keeps running beside the alert worker.
        self.watch = asyncio.create_task(self.stalls.run(self.alert_stop), name="seekbell-stalls")
        await asyncio.sleep(0)
        if self.active:
            for name in self.tasks:
                if self.active:
                    await database_call(self._runtime_transition, name, False)

    async def check_source(self, website_id="nodeseek"):
        if not self.active:
            raise ProbeConflict("后台未运行，请先查看运行中心。")
        source = self.sources.get(website_id)
        if source is None:
            raise ProbeConflict("该网站尚未支持。")
        task = asyncio.current_task()
        self.probes.add(task)
        try:
            return await check(source)
        finally:
            self.probes.discard(task)

    async def aclose(self):
        self.status = "stopping"
        self.stop.set()
        self.alert_stop.set()
        try:
            tasks = {*self.tasks.values(), *self.probes, *self.reports}
            if self.watch is not None:
                tasks.add(self.watch)
            if tasks:
                _, pending = await asyncio.wait(
                    tasks,
                    timeout=self.shutdown_grace,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            # Actors have joined, including any shielded database work.
            if self._owns_engine_manager:
                await self.engine_manager.aclose()
            await self.client.aclose()
            self.status = "stopped"


def status(request):
    return request.app.state.runtime.snapshot()
