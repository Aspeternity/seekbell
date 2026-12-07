"""RC.2 Round-1 code review regression & concurrency reproducers (H01–H04, M01–M03)."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from seekbell.collectors.base import ENGINE_CLOAKBROWSER, ENGINE_HTTPX
from seekbell.config import Settings
from seekbell.db.models import (
    AlertDelivery,
    HotlistSnapshot,
    ManualDelivery,
    NotificationTarget,
    Outbox,
    SeenPost,
    SourceState,
    SystemEvent,
    SystemState,
    WebsiteRequestState,
)
from seekbell.db.runtime import create_database_engine, migrate
from seekbell.db.transactions import write_session
from seekbell.domain.delivery import SendResult
from seekbell.domain.errors import SourceFailure
from seekbell.main import create_app
from seekbell.services.alerts import AlertWorker, observe
from seekbell.services.hotlists import HotlistService
from seekbell.services.ingestion import Ingestion
from seekbell.services.manual_sending import ManualSending
from seekbell.services.request_budget import WebsiteRequestBudget
from seekbell.services.runtime_state import (
    reset_hotlist_cycle,
    reset_source_cycle,
)
from seekbell.services.website_removal import remove_preview, remove_website_data
from seekbell.sites.hotlists import parse_nodeseek_snapshot
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from tests.core_helpers import batch
from tests.hotlist_helpers import snapshot
from tests.linuxdo_helpers import linuxdo_rss
from tests.rss_samples import Chunks
from tests.runtime_helpers import PassiveRuntime
from tests.test_management import authenticate


def _install_site(client: TestClient, website_id: str = "nodeseek", *, enabled: bool = False):
    res = client.post("/api/manage/websites", json={"adapter_id": website_id})
    assert res.status_code == 201
    if enabled:
        upd = client.put(
            f"/api/manage/websites/{website_id}",
            json={"enabled": True, "interval": 60},
        )
        assert upd.status_code == 200


def _seed_target(client: TestClient) -> str:
    res = client.post(
        "/api/manage/targets",
        json={
            "name": "RC2 Review Webhook",
            "kind": "webhook",
            "enabled": True,
            "config": {"url": "https://hooks.example.test/rc2-review"},
        },
    )
    assert res.status_code == 201
    return res.json()["id"]


# ---------------------------------------------------------------------------
# H01: Hotlist in-memory generation vs DB generation desync, duplicate & OOO
# ---------------------------------------------------------------------------


def test_h01_hotlist_generation_sync_idempotent_out_of_order_and_concurrent(tmp_path):
    """DB persisted generation is authoritative; duplicate/delayed/OOO callbacks never desync."""
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    now = [time.time()]
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True)

        async def scenario():
            def handler(request):
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    stream=Chunks(json.dumps(snapshot("realtime", count=4, now=now[0])).encode()),
                )

            hotlists = HotlistService(
                engine=app.state.engine,
                clock=lambda: now[0],
                transport=httpx.MockTransport(handler),
            )
            try:
                # 1. Commit DB generation=2 (simulating engine switch or manual reset).
                with write_session(app.state.engine) as session:
                    res = reset_hotlist_cycle(session, "nodeseek", reason="manual_reset", at=now[0])
                    assert res["state_generation"] == 2

                # 2. _prepare() runs BEFORE delayed reset_site(..., state_generation=2) arrives.
                await hotlists._prepare("nodeseek", "realtime")
                assert hotlists.site_generations["nodeseek"] == 2

                # 3. Delayed & duplicate reset_site callbacks arrive with state_generation=2.
                hotlists.reset_site("nodeseek", state_generation=2, clear_cache=False)
                hotlists.reset_site("nodeseek", state_generation=2, clear_cache=False)
                assert hotlists.site_generations["nodeseek"] == 2

                # 4. Subsequent valid gen-2 refresh MUST persist to DB (not rejected as gen=3!).
                out = await hotlists.get("nodeseek", "realtime")
                assert len(out["items"]) == 4
                with Session(app.state.engine) as session:
                    row = session.get(HotlistSnapshot, ("nodeseek", "bimg", "realtime"))
                    assert row is not None
                    assert len(row.items) == 4

                # 5. Out-of-order callbacks: DB moves to gen=3, gen=3 reset runs first,
                #    then stale gen=2 callback arrives late while a gen-3 refresh is running.
                with write_session(app.state.engine) as session:
                    res3 = reset_hotlist_cycle(
                        session, "nodeseek", reason="engine_switched", at=now[0] + 10
                    )
                    assert res3["state_generation"] == 3
                hotlists.reset_site("nodeseek", state_generation=3, clear_cache=False)
                assert hotlists.site_generations["nodeseek"] == 3

                started = asyncio.Event()
                release = asyncio.Event()

                async def slow_handler(request):
                    started.set()
                    await release.wait()
                    return httpx.Response(
                        200,
                        headers={"Content-Type": "application/json"},
                        stream=Chunks(
                            json.dumps(snapshot("realtime", count=7, now=now[0] + 10)).encode()
                        ),
                    )

                slow_client = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
                old_client = hotlists.client
                hotlists.client = slow_client
                hotlists._httpx_engine.client = slow_client
                try:
                    now[0] += 10
                    _, _, refresh_task, _ = await hotlists._ensure("nodeseek", "realtime")
                    assert refresh_task is not None
                    await asyncio.wait_for(started.wait(), timeout=3)
                    # Late stale gen=2 callback must be ignored and MUST NOT cancel gen-3 refresh!
                    hotlists.reset_site("nodeseek", state_generation=2, clear_cache=False)
                    assert hotlists.site_generations["nodeseek"] == 3
                    release.set()
                    await refresh_task
                    with Session(app.state.engine) as session:
                        row = session.get(HotlistSnapshot, ("nodeseek", "bimg", "realtime"))
                        assert row is not None and len(row.items) == 7
                finally:
                    hotlists.client = old_client
                    hotlists._httpx_engine.client = old_client
                    await slow_client.aclose()
            finally:
                await hotlists.aclose()

        asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H02: Full website removal protects in-flight ManualDelivery & AlertDelivery
#      while ignoring historical orphaned incomplete records
# ---------------------------------------------------------------------------


class _BlockingNotifier:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def send(self, target_snapshot, message):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return SendResult(status="success", code=None)


def test_h02_full_removal_protects_inflight_manual_and_alert_deliveries_without_orphan_lockout(
    tmp_path,
):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    now = time.time()
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True)
        target_id = _seed_target(client)

        # Configure system alert to use this target with 0 delay so AlertWorker claims immediately.
        alert_cfg = client.get("/api/manage/alerts").json()
        assert (
            client.put(
                "/api/manage/alerts",
                json={
                    "enabled": True,
                    "target_ids": [target_id],
                    "delay_seconds": 0,
                    "remind_seconds": 0,
                    "revision": alert_cfg["revision"],
                },
            ).status_code
            == 200
        )

        # Seed an Outbox event (already sent, eligible for manual resend) and a source fault alert.
        with write_session(app.state.engine) as session:
            target = session.get(NotificationTarget, target_id)
            session.add(
                SeenPost(website_id="nodeseek", external_post_id="5001", first_seen_at=now - 30)
            )
            session.flush()
            session.add(
                Outbox(
                    id="ev-manual-1",
                    website_id="nodeseek",
                    external_post_id="5001",
                    target_id=target_id,
                    target_snapshot={"id": target.id, "name": target.name, "kind": target.kind},
                    status="sent",
                    attempt_count=1,
                    available_at=now - 10,
                    created_at=now - 20,
                    payload={
                        "schema_version": 2,
                        "type": "post_match",
                        "website_id": "nodeseek",
                        "post": {
                            "website_id": "nodeseek",
                            "external_post_id": "5001",
                            "title": "In-flight Manual Guard",
                            "summary": "body",
                            "url": "https://www.nodeseek.com/post-5001-1",
                        },
                        "matched_tasks": [{"id": "t1", "version": 1, "name": "task"}],
                    },
                )
            )
            observe(
                session,
                "source:nodeseek-rss",
                label="NodeSeek 官方 RSS",
                fault=True,
                code="http_503",
                at=now - 10,
            )

        async def scenario():
            # --- Part A: In-flight ManualDelivery blocks Option B removal ---
            manual_notifier = _BlockingNotifier()
            manual_svc = ManualSending(
                app.state.engine, {"webhook": manual_notifier}, timeout=10, clock=lambda: now
            )
            send_task = asyncio.create_task(manual_svc.run("ev-manual-1", key="man-inflight-1"))
            await asyncio.wait_for(manual_notifier.started.wait(), timeout=3)

            preview = remove_preview(
                app.state.engine,
                "nodeseek",
                at=now,
                **(
                    {"active_manual_ids": manual_svc.in_flight_ids()}
                    if hasattr(manual_svc, "in_flight_ids")
                    else {}
                ),
            )
            assert preview["can_delete_data"] is False
            assert preview["active_leased_deliveries"] >= 1
            with pytest.raises(Exception, match="正在发送"):
                remove_website_data(
                    app.state.engine,
                    "nodeseek",
                    delete_data=True,
                    confirmation=preview["confirmation"],
                    at=now,
                    **(
                        {"active_manual_ids": manual_svc.in_flight_ids()}
                        if hasattr(manual_svc, "in_flight_ids")
                        else {}
                    ),
                )

            manual_notifier.release.set()
            await send_task
            with Session(app.state.engine) as session:
                row = session.get(ManualDelivery, "man-inflight-1")
                assert row is not None and row.result == "success"

            # --- Part B: In-flight AlertDelivery blocks Option B removal ---
            alert_notifier = _BlockingNotifier()
            alert_worker = AlertWorker(
                app.state.engine, {"webhook": alert_notifier}, timeout=10, clock=lambda: now
            )
            alert_task = asyncio.create_task(alert_worker.run_once())
            await asyncio.wait_for(alert_notifier.started.wait(), timeout=3)

            preview_a = remove_preview(
                app.state.engine,
                "nodeseek",
                at=now,
                **(
                    {"active_alert_ids": alert_worker.in_flight_ids()}
                    if hasattr(alert_worker, "in_flight_ids")
                    else {}
                ),
            )
            assert preview_a["can_delete_data"] is False
            assert preview_a["active_leased_deliveries"] >= 1
            with pytest.raises(Exception, match="正在发送"):
                remove_website_data(
                    app.state.engine,
                    "nodeseek",
                    delete_data=True,
                    confirmation=preview_a["confirmation"],
                    at=now,
                    **(
                        {"active_alert_ids": alert_worker.in_flight_ids()}
                        if hasattr(alert_worker, "in_flight_ids")
                        else {}
                    ),
                )

            alert_notifier.release.set()
            assert await alert_task is True

            # --- Part C: Historical orphaned incomplete records do NOT permanently block ---
            with write_session(app.state.engine) as session:
                target = session.get(NotificationTarget, target_id)
                orphan_evt = SystemEvent(
                    id="evt-orphan-old",
                    component="source:nodeseek-rss",
                    generation=99,
                    phase="fault",
                    label="NodeSeek 官方 RSS",
                    code="http_503",
                    at=now - 7200,
                )
                session.add(orphan_evt)
                session.flush()
                session.add(
                    ManualDelivery(
                        id="man-orphan-old",
                        source_event_id="ev-manual-1",
                        target_id=target_id,
                        target_snapshot={"id": target.id, "name": target.name, "kind": target.kind},
                        payload={"website_id": "nodeseek"},
                        started_at=now - 7200,
                        finished_at=None,
                        result="unknown",
                        error_code="send_not_completed",
                    )
                )
                session.add(
                    AlertDelivery(
                        id="alert-orphan-old",
                        event_id=orphan_evt.id,
                        target_id=target_id,
                        target_snapshot={"id": target.id, "name": target.name, "kind": target.kind},
                        started_at=now - 7200,
                        finished_at=None,
                        result="unknown",
                        error_code="alert_not_completed",
                    )
                )

            preview_ok = remove_preview(app.state.engine, "nodeseek", at=now)
            assert preview_ok["active_leased_deliveries"] == 0
            assert preview_ok["can_delete_data"] is True
            done = remove_website_data(
                app.state.engine,
                "nodeseek",
                delete_data=True,
                confirmation=preview_ok["confirmation"],
                at=now,
            )
            assert done["ok"] is True and done["mode"] == "delete_data"

        asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H03: Hotlist reset / engine switch schedules verification despite fresh cache
# ---------------------------------------------------------------------------


def test_h03_hotlist_reset_and_engine_switch_schedule_verify_despite_fresh_cache(tmp_path):
    """Preserved fresh hotlist cache must NOT block immediate new-cycle verification."""
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    now = [2_000_000.0]
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True)
        _install_site(client, "linuxdo", enabled=True)

        async def scenario():
            calls = []

            def handler(request):
                calls.append(str(request.url))
                if request.url.host == "linux.do":
                    return httpx.Response(
                        200,
                        headers={"Content-Type": "application/rss+xml"},
                        stream=Chunks(linuxdo_rss(8101, 8102)),
                    )
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    stream=Chunks(
                        json.dumps(snapshot("realtime", count=len(calls) + 2, now=now[0])).encode()
                    ),
                )

            budget = WebsiteRequestBudget(app.state.engine, clock=lambda: now[0])
            hotlists = HotlistService(
                engine=app.state.engine,
                clock=lambda: now[0],
                request_budget=budget,
                transport=httpx.MockTransport(handler),
            )
            try:
                # 1. Initial fetch populates fresh snapshot (interval=600s).
                first = await hotlists.get("nodeseek", "realtime")
                assert len(first["items"]) == 3
                assert len(calls) == 1

                # 2. Only 30s later (570s left on cache TTL), reset hotlist cycle.
                now[0] += 30
                with write_session(app.state.engine) as session:
                    reset_res = reset_hotlist_cycle(
                        session, "nodeseek", reason="manual_reset", at=now[0]
                    )
                hotlists.reset_site(
                    "nodeseek",
                    state_generation=reset_res["state_generation"],
                    clear_cache=False,
                )

                # Cache MUST still be preserved for display.
                assert ("nodeseek", "bimg", "realtime") in hotlists.cache

                # Calling _ensure() MUST immediately start a new-cycle verification refresh
                # despite 570s remaining on the old cache TTL!
                _, _, task, _ = await hotlists._ensure("nodeseek", "realtime")
                assert task is not None
                await task
                assert len(calls) == 2
                assert hotlists.states[("nodeseek", "bimg", "realtime")]["pending_verify"] is False

                # Once verified, normal freshness TTL applies again (no immediate re-fetch).
                now[0] += 5
                _, _, task_after, _ = await hotlists._ensure("nodeseek", "realtime")
                assert task_after is None

                # 3. On Linux DO, pending_verify MUST still obey active site_cooldown / Retry-After.
                budget.failed(SourceFailure("http_429", retry_after=120), now[0])
                with write_session(app.state.engine) as session:
                    ld_reset = reset_hotlist_cycle(
                        session, "linuxdo", reason="manual_reset", at=now[0]
                    )
                hotlists.reset_site(
                    "linuxdo",
                    state_generation=ld_reset["state_generation"],
                    clear_cache=False,
                )
                ld_key, _, blocked_task, _ = await hotlists._ensure("linuxdo", "hot")
                assert blocked_task is None
                assert hotlists.states[ld_key]["deferred"] is True
                assert hotlists.states[ld_key]["pending_verify"] is True

                # After Retry-After expires, verification runs immediately!
                now[0] += 121
                _, _, due_task, _ = await hotlists._ensure("linuxdo", "hot")
                assert due_task is not None
                await due_task
                assert hotlists.states[ld_key]["pending_verify"] is False
            finally:
                await hotlists.aclose()

        asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H04: Atomic in-transaction budget generation check & RSS/hotlist isolation
# ---------------------------------------------------------------------------


def test_h04_request_budget_atomic_generation_check_and_rss_hotlist_isolation(tmp_path):
    """Budget mutations check generation inside the same write_session; RSS & hotlist isolated."""
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    now = [3_000_000.0]
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "linuxdo", enabled=True)

        # --- Part A: RSS engine-local backoff is isolated from hotlist reset & hotlist reads ---
        budget = WebsiteRequestBudget(app.state.engine, clock=lambda: now[0])
        budget.failed(
            SourceFailure("cdp_connect_failed", engine=ENGINE_CLOAKBROWSER),
            now[0],
            engine_id=ENGINE_CLOAKBROWSER,
        )
        with Session(app.state.engine) as session:
            req_before = session.get(WebsiteRequestState, "linuxdo")
            assert req_before.engine_backoff_until > now[0]
            saved_backoff_until = req_before.engine_backoff_until

        # Hotlist manual reset MUST NOT clear RSS's engine_backoff_until!
        with write_session(app.state.engine) as session:
            reset_hotlist_cycle(session, "linuxdo", reason="manual_reset", at=now[0])
        with Session(app.state.engine) as session:
            req_after_hl = session.get(WebsiteRequestState, "linuxdo")
            assert req_after_hl.engine_backoff_until == saved_backoff_until

        # Auxiliary hotlist request MUST NOT be blocked by RSS's engine-local backoff!
        async def run_hotlist_during_rss_engine_backoff():
            called = False
            async with budget.request("linuxdo", auxiliary=True, engine_id=ENGINE_HTTPX):
                called = True
            assert called is True

        asyncio.run(run_hotlist_during_rss_engine_backoff())

        # RSS reset clears ONLY RSS engine_backoff_until, preserving site_cooldown / Retry-After.
        now[0] += 10
        budget.failed(
            SourceFailure("access_challenge", retry_after=240, engine=ENGINE_HTTPX),
            now[0],
            engine_id=ENGINE_HTTPX,
        )
        with write_session(app.state.engine) as session:
            reset_source_cycle(session, "linuxdo", reason="manual_reset", at=now[0])
        with Session(app.state.engine) as session:
            req_after_rss = session.get(WebsiteRequestState, "linuxdo")
            assert req_after_rss.engine_backoff_until == 0
            assert req_after_rss.retry_after_until == now[0] + 240
            assert req_after_rss.site_cooldown_until > now[0]

        # --- Part B: Atomic in-transaction generation check prevents TOCTOU race ---
        # Clear cooldown to test stale failed/succeeded racing with an engine reset.
        now[0] += 600
        with Session(app.state.engine) as session:
            gen_before = int(session.get(SourceState, "linuxdo-rss").state_generation or 1)

        # Simulate a reset occurring RIGHT BEFORE write_session updates WebsiteRequestState:
        # In the old two-transaction implementation, checking `is_current` before `failed()`
        # allowed a concurrent reset between the two transactions to be clobbered!
        async def race_toctou():
            seen_sessions = []

            def check_gen(session):
                assert isinstance(session, Session) and session.in_transaction()
                seen_sessions.append(True)
                state = session.get(SourceState, "linuxdo-rss")
                return int(state.state_generation or 1) == gen_before

            # 1. Stale failure racing with reset right before failed() transaction
            with pytest.raises(SourceFailure):
                async with budget.request(
                    "linuxdo",
                    auxiliary=False,
                    engine_id=ENGINE_CLOAKBROWSER,
                    is_current=check_gen,
                ):
                    # Reset commits while request is in flight!
                    with write_session(app.state.engine) as session:
                        reset_source_cycle(session, "linuxdo", reason="engine_switched", at=now[0])
                    raise SourceFailure("cdp_connect_failed", engine=ENGINE_CLOAKBROWSER)

            assert len(seen_sessions) >= 2  # checked inside reserve() AND failed() transactions
            with Session(app.state.engine) as session:
                row = session.get(WebsiteRequestState, "linuxdo")
                assert row.engine_backoff_until == 0, "Stale engine failure leaked into new cycle"

            # 2. Stale success racing with reset + new cycle backoff must NOT wipe new backoff!
            now[0] += 5
            with Session(app.state.engine) as session:
                gen_mid = int(session.get(SourceState, "linuxdo-rss").state_generation or 1)

            def check_mid(session):
                assert isinstance(session, Session) and session.in_transaction()
                state = session.get(SourceState, "linuxdo-rss")
                return int(state.state_generation or 1) == gen_mid

            async with budget.request(
                "linuxdo",
                auxiliary=False,
                engine_id=ENGINE_HTTPX,
                is_current=check_mid,
            ):
                # New cycle starts and records a site cooldown while old request is in flight.
                with write_session(app.state.engine) as session:
                    reset_source_cycle(session, "linuxdo", reason="engine_switched", at=now[0])
                budget.failed(SourceFailure("http_429", retry_after=180), now[0])

            with Session(app.state.engine) as session:
                row = session.get(WebsiteRequestState, "linuxdo")
                assert row.retry_after_until == now[0] + 180
                assert row.rate_limit_until > now[0]

        asyncio.run(race_toctou())


# ---------------------------------------------------------------------------
# M01: Confirmation token binds exact preview counts and rejects data drift
# ---------------------------------------------------------------------------


def test_m01_remove_confirmation_binds_preview_counts_and_rejects_drift(tmp_path):
    """If site business data changes after remove-preview, old token MUST be rejected (409)."""
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True)
        ingestion = Ingestion(app.state.engine)
        ingestion.ingest("nodeseek-rss", batch(6101, 6102), at=100)

        preview1 = client.get("/api/manage/websites/nodeseek/remove-preview").json()
        assert preview1["counts"]["posts"] == 2
        token1 = preview1["confirmation"]

        # New post arrives AFTER preview (state_generation did NOT change!).
        ingestion.ingest("nodeseek-rss", batch(6101, 6102, 6103), at=120)

        stale_del = client.request(
            "DELETE",
            "/api/manage/websites/nodeseek",
            json={"delete_data": True, "confirmation": token1},
        )
        assert stale_del.status_code == 409

        # Refreshing preview yields updated counts & valid token.
        preview2 = client.get("/api/manage/websites/nodeseek/remove-preview").json()
        assert preview2["counts"]["posts"] == 3
        assert preview2["confirmation"] != token1
        ok_del = client.request(
            "DELETE",
            "/api/manage/websites/nodeseek",
            json={"delete_data": True, "confirmation": preview2["confirmation"]},
        )
        assert ok_del.status_code == 200
        assert ok_del.json()["deleted"]["posts"] == 3


# ---------------------------------------------------------------------------
# M02: Website removed in RC.1 (0024) re-added after upgrade to RC.2 (0025)
# ---------------------------------------------------------------------------


def test_m02_rc1_removed_website_readd_starts_fresh_cycle_without_reviving_fault(tmp_path):
    """Site removed in RC.1 with leftover state/fault must enter a clean cycle on re-add."""
    engine = create_database_engine(Settings(data_dir=tmp_path))
    now = time.time()
    try:
        migrate(engine, "0024_collection_engines")
        # Simulate RC.1 state: nodeseek failed 42 times, has an active SystemState fault +
        # failed SourceProbe, and was then removed in RC.1 (WebsiteInstallation deleted only).
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE source_states SET initialized=1, needs_baseline=1, failures=42, "
                    "last_error_code='access_challenge', last_attempt_at=:at, "
                    "next_attempt_at=:next_at WHERE source_id='nodeseek-rss'"
                ),
                {"at": now - 600, "next_at": now + 300},
            )
            conn.execute(
                text(
                    "INSERT INTO source_probes(source_id, started_at, finished_at, "
                    "next_attempt_at, status, code, engine_id, http_status) "
                    "VALUES ('nodeseek-rss', :at, :at, :next_at, 'failure', "
                    "'access_challenge', 'httpx', 403)"
                ),
                {"at": now - 500, "next_at": now + 300},
            )
            conn.execute(
                text(
                    "INSERT INTO system_states"
                    "(component, fault, generation, label, code, updated_at) "
                    "VALUES ('source:nodeseek-rss', 1, 1, 'NodeSeek 官方 RSS', "
                    "'access_challenge', :at)"
                ),
                {"at": now - 600},
            )
            conn.execute(
                text(
                    "INSERT INTO system_events"
                    "(id, component, generation, phase, label, code, at) "
                    "VALUES ('rc1-fault-1', 'source:nodeseek-rss', 1, 'fault', "
                    "'NodeSeek 官方 RSS', 'access_challenge', :at)"
                ),
                {"at": now - 600},
            )
            # WebsiteInstallation is absent because user removed nodeseek in RC.1!
            assert (
                conn.execute(
                    text("SELECT count(*) FROM website_installations WHERE website_id='nodeseek'")
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()

    # Boot RC.2 app (runs 0025 migration automatically) and re-add nodeseek.
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        assert (
            client.post("/api/manage/websites", json={"adapter_id": "nodeseek"}).status_code == 201
        )
        assert (
            client.put(
                "/api/manage/websites/nodeseek",
                json={"enabled": True, "interval": 60},
            ).status_code
            == 200
        )

        with Session(app.state.engine) as session:
            state = session.get(SourceState, "nodeseek-rss")
            assert state.state_generation >= 2
            assert state.failures == 0
            assert state.last_error_code is None
            assert state.needs_baseline is True
            sys_state = session.get(SystemState, "source:nodeseek-rss")
            assert sys_state is not None and sys_state.fault is False
            phases = list(
                session.scalars(
                    select(SystemEvent.phase).where(
                        SystemEvent.component == "source:nodeseek-rss",
                        SystemEvent.generation == 1,
                    )
                )
            )
            assert "closed" in phases
            assert "recovery" not in phases

        # Operations Center must show zero active faults for re-added nodeseek.
        ops = client.get("/api/manage/operations/status").json()
        assert not [p for p in ops["problems"] if p["key"] == "source:nodeseek-rss"]

        # Old RC.1 probe must be marked as historical (not current cycle).
        probe = client.get("/api/manage/websites/nodeseek/connection-test").json()
        assert probe is not None
        assert probe["is_current_cycle"] is False


# ---------------------------------------------------------------------------
# M03: Concurrent _prepare() DB snapshot load vs Option B full removal
# ---------------------------------------------------------------------------


def test_m03_hotlist_prepare_load_concurrent_with_full_removal_cannot_resurrect_cache(tmp_path):
    """Stale _load() completing after Option B purge must NOT repopulate self.cache or loaded."""
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    now = time.time()
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True)

        # Seed persisted hotlist snapshot in DB.
        with write_session(app.state.engine) as session:
            parsed_snap = parse_nodeseek_snapshot(
                json.dumps(snapshot("realtime", count=5, now=now - 10)).encode(), now - 10
            )
            session.add(
                HotlistSnapshot(
                    website_id="nodeseek",
                    provider_id="bimg",
                    period="realtime",
                    fetched_at=now - 10,
                    source_updated_at=now - 10,
                    engine_id=ENGINE_HTTPX,
                    items=parsed_snap["items"],
                )
            )

        async def scenario():
            hotlists = HotlistService(engine=app.state.engine, clock=lambda: now)
            orig_load = hotlists._load
            read_done = threading.Event()
            allow_return = threading.Event()

            def gated_load(key):
                result = orig_load(key)
                read_done.set()
                allow_return.wait(timeout=5)
                return result

            hotlists._load = gated_load
            try:
                # 1. Start _prepare(); it reads the old DB snapshot and pauses before returning.
                prep_task = asyncio.create_task(hotlists._prepare("nodeseek", "realtime"))
                assert await asyncio.to_thread(read_done.wait, 5)

                # 2. Execute Option B full removal + reset_site_async(clear_cache=True).
                preview = remove_preview(app.state.engine, "nodeseek", at=now)
                removed = remove_website_data(
                    app.state.engine,
                    "nodeseek",
                    delete_data=True,
                    confirmation=preview["confirmation"],
                    at=now,
                )
                await hotlists.reset_site_async(
                    "nodeseek",
                    state_generation=removed["hotlist_generation"],
                    clear_cache=True,
                )

                # 3. Release stale _load() return and let _prepare() finish.
                allow_return.set()
                await prep_task

                # Neither cache nor loaded may retain the deleted snapshot!
                key = ("nodeseek", "bimg", "realtime")
                assert key not in hotlists.cache, "Deleted hotlist snapshot resurrected into cache!"
                assert key not in hotlists.loaded, "Deleted key marked loaded after clear_cache!"

                # 4. Re-adding nodeseek schedules cleanly in the new cycle and persists fresh data.
                hotlists._load = orig_load
                assert (
                    client.post("/api/manage/websites", json={"adapter_id": "nodeseek"}).status_code
                    == 201
                )

                def fresh_handler(request):
                    return httpx.Response(
                        200,
                        headers={"Content-Type": "application/json"},
                        stream=Chunks(
                            json.dumps(snapshot("realtime", count=6, now=now + 20)).encode()
                        ),
                    )

                fresh_client = httpx.AsyncClient(transport=httpx.MockTransport(fresh_handler))
                old_client = hotlists.client
                hotlists.client = fresh_client
                hotlists._httpx_engine.client = fresh_client
                try:
                    fresh = await hotlists.get("nodeseek", "realtime")
                    assert len(fresh["items"]) == 6
                    with Session(app.state.engine) as session:
                        row = session.get(HotlistSnapshot, key)
                        assert row is not None and len(row.items) == 6
                finally:
                    hotlists.client = old_client
                    hotlists._httpx_engine.client = old_client
                    await fresh_client.aclose()
            finally:
                allow_return.set()
                await hotlists.aclose()

        asyncio.run(scenario())
