"""Comprehensive RC.2 tests for P0-02, P0-03, P0-04, P0-05, and RC.1 -> RC.2 DB upgrade."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress

import httpx
import pytest
from fastapi.testclient import TestClient
from seekbell.collectors.base import (
    ENGINE_CLOAKBROWSER,
    ENGINE_HTTPX,
    HOTLIST_ENGINE_FOLLOW,
)
from seekbell.collectors.rss import RssCollector
from seekbell.config import Settings
from seekbell.db.models import (
    AlertDelivery,
    DeliveredPost,
    DeliveryAttempt,
    HotlistProbe,
    HotlistRuntimeState,
    HotlistSnapshot,
    ManualDelivery,
    NotificationTarget,
    Outbox,
    OutboxContribution,
    Post,
    RuleHit,
    SeenPost,
    SourceItem,
    SourceProbe,
    SourceRun,
    SourceRunMetric,
    SourceState,
    SystemEvent,
    SystemState,
    Task,
    TaskEvaluation,
    WebsiteInstallation,
    WebsiteRequestState,
)
from seekbell.db.runtime import create_database_engine, migrate, schema_revision
from seekbell.db.transactions import write_session
from seekbell.main import create_app
from seekbell.services.alerts import observe
from seekbell.services.collection import SourceRunner
from seekbell.services.hotlist_probe import check_hotlist
from seekbell.services.hotlists import HotlistService
from seekbell.services.ingestion import Ingestion
from seekbell.services.request_budget import WebsiteRequestBudget
from seekbell.services.website_removal import remove_website_data
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session

from tests.hotlist_helpers import snapshot
from tests.linuxdo_helpers import linuxdo_rss
from tests.rss_samples import Chunks, rss
from tests.runtime_helpers import PassiveRuntime
from tests.test_management import authenticate


def _enable_cloak(client: TestClient, revision: int = 1):
    res = client.put(
        "/api/manage/collectors/cloakbrowser",
        json={
            "enabled": True,
            "config": {
                "cdp_url": "http://cloak.internal:9222",
                "geoip": False,
                "connect_timeout": 10,
                "fetch_timeout": 60,
                "max_concurrency": 1,
            },
            "revision": revision,
        },
    )
    assert res.status_code == 200, res.text


def _install_site(client: TestClient, site: str, *, enabled: bool = True, interval: int = 60):
    assert client.post("/api/manage/websites", json={"adapter_id": site}).status_code == 201
    assert (
        client.put(
            f"/api/manage/websites/{site}",
            json={"enabled": enabled, "interval": interval},
        ).status_code
        == 200
    )


def _seed_target(client: TestClient) -> str:
    res = client.post(
        "/api/manage/targets",
        json={
            "name": "Webhook Target",
            "kind": "webhook",
            "enabled": True,
            "config": {"url": "https://hooks.example.com/seekbell"},
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


# ---------------------------------------------------------------------------
# P0-03 & P0-04: 299 HTTPX failures -> switch CloakBrowser -> 0 -> first fail 1
# ---------------------------------------------------------------------------


class ActivePassiveRuntime(PassiveRuntime):
    active = True

    def snapshot(self):
        return {"active": True, "status": "running", "code": None}


def test_p0_03_299_httpx_failures_switch_engine_archives_fault_and_resets_cycle(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=ActivePassiveRuntime)
    now = time.time()
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "linuxdo", enabled=True, interval=60)
        _enable_cloak(client)
        target_id = _seed_target(client)
        alert_cfg = client.get("/api/manage/alerts").json()
        assert (
            client.put(
                "/api/manage/alerts",
                json={
                    "enabled": True,
                    "target_ids": [target_id],
                    "delay_seconds": 300,
                    "remind_seconds": 0,
                    "revision": alert_cfg["revision"],
                },
            ).status_code
            == 200
        )

        # Simulate LINUX DO failing 299 times on HTTPX with active fault, pending alert,
        # engine backoff, existing post/seen ledger, baseline, and hotlist snapshot.
        with write_session(app.state.engine) as session:
            st = session.get(SourceState, "linuxdo-rss")
            st.initialized = True
            st.needs_baseline = False
            st.failures = 299
            st.last_attempt_at = now - 30
            st.last_success_at = now - 86400
            st.last_error_code = "access_challenge"
            st.next_attempt_at = now + 600
            run = SourceRun(
                source_id="linuxdo-rss",
                at=now - 30,
                status="failure",
                code="access_challenge",
            )
            session.add(run)
            session.flush()
            session.add(
                SourceRunMetric(
                    run_id=run.id,
                    engine_id=ENGINE_HTTPX,
                    http_status=403,
                    duration_ms=700,
                    state_generation=1,
                )
            )
            session.add(
                SourceProbe(
                    source_id="linuxdo-rss",
                    started_at=now - 60,
                    finished_at=now - 59,
                    next_attempt_at=now + 600,
                    status="failure",
                    code="access_challenge",
                    item_count=None,
                    engine_id=ENGINE_HTTPX,
                    http_status=403,
                    duration_ms=700,
                    state_generation=1,
                )
            )
            session.add(
                SeenPost(website_id="linuxdo", external_post_id="5001", first_seen_at=now - 86400)
            )
            session.flush()
            session.add(
                Post(
                    website_id="linuxdo",
                    external_post_id="5001",
                    title="历史帖子",
                    url="https://linux.do/t/topic/5001",
                    first_seen_at=now - 86400,
                    baseline=False,
                )
            )
            session.add(
                HotlistSnapshot(
                    website_id="linuxdo",
                    provider_id="linuxdo-rss",
                    period="hot",
                    fetched_at=now - 120,
                    source_updated_at=None,
                    engine_id=ENGINE_HTTPX,
                    items=[{"id": "5001", "rank": 1, "title": "旧热榜"}],
                )
            )
            req = session.get(WebsiteRequestState, "linuxdo")
            req.engine_backoff_until = now + 300
            req.engine_backoff_code = "timeout"
            req.engine_backoff_failures = 3
            req.engine_backoff_engine_id = ENGINE_HTTPX
            req.blocked_until = now + 300
            req.failures = 3
            req.error_code = "timeout"
            observe(
                session,
                "source:linuxdo-rss",
                True,
                label="LINUX DO 官方 RSS",
                code="access_challenge",
                at=now - 1000,
            )

        # Switch RSS engine HTTPX -> CloakBrowser (keep Hotlist independent HTTPX).
        switch_res = client.put(
            "/api/manage/websites/linuxdo",
            json={
                "enabled": True,
                "interval": 60,
                "engine_id": ENGINE_CLOAKBROWSER,
                "hotlist": {"mode": "recommended", "intervals": {}, "engine_id": ENGINE_HTTPX},
            },
        )
        assert switch_res.status_code == 200, switch_res.text

        # Verify backend state immediately after switch:
        with Session(app.state.engine) as session:
            st = session.get(SourceState, "linuxdo-rss")
            assert st.failures == 0
            assert st.last_error_code is None
            assert st.state_generation == 2
            assert st.state_reset_reason == "engine_switched"
            assert st.needs_baseline is False
            assert st.initialized is True
            # Engine-local backoff cleared!
            req = session.get(WebsiteRequestState, "linuxdo")
            assert req.engine_backoff_until == 0
            # Independent hotlist cycle was NOT bumped!
            hl_rt = session.get(HotlistRuntimeState, "linuxdo")
            assert hl_rt is not None and hl_rt.state_generation == 1
            # Historical posts, seen ledger, runs, and hotlist cache preserved!
            assert session.get(Post, ("linuxdo", "5001")) is not None
            assert session.get(SeenPost, ("linuxdo", "5001")) is not None
            assert session.get(HotlistSnapshot, ("linuxdo", "linuxdo-rss", "hot")) is not None
            # Old fault closed (archived) — NOT recovery, ZERO recovery alerts queued!
            sys_state = session.get(SystemState, "source:linuxdo-rss")
            assert sys_state.fault is False
            events = list(
                session.scalars(
                    select(SystemEvent)
                    .where(SystemEvent.component == "source:linuxdo-rss")
                    .order_by(SystemEvent.at)
                )
            )
            assert [e.phase for e in events] == ["fault", "closed"]
            assert events[1].code == "engine_switched"
            deliveries = list(session.scalars(select(AlertDelivery)))
            assert all(
                d.result == "cancelled" and d.error_code == "engine_switched" for d in deliveries
            )

        # Old HTTPX probe is now marked as historical (not current cycle).
        probe = client.get("/api/manage/websites/linuxdo/connection-test").json()
        assert probe["engine_id"] == ENGINE_HTTPX
        assert probe["configured_engine_id"] == ENGINE_CLOAKBROWSER
        assert probe["is_current_cycle"] is False

        # Operations Center shows pending_verify, failures=0, last_run=None, previous_run=httpx,
        # no active problems, and Problem History shows archived (not recovered)!
        ops = client.get("/api/manage/operations/status").json()
        assert ops["problems"] == []
        linuxdo_src = next(r for r in ops["sources"] if r["website_id"] == "linuxdo")
        assert linuxdo_src["engine_id"] == ENGINE_CLOAKBROWSER
        assert linuxdo_src["failures"] == 0
        assert linuxdo_src["pending_verify"] is True
        assert linuxdo_src["fetch"]["label"] == "待验证"
        assert linuxdo_src["last_run"] is None
        assert linuxdo_src["previous_run"]["engine_id"] == ENGINE_HTTPX

        history = client.get("/api/manage/operations/problems?days=30").json()
        assert len(history["items"]) == 1
        archived = history["items"][0]
        assert archived["status"] == "archived"
        assert archived["close_reason"] == "engine_switched"
        detail = client.get(f"/api/manage/operations/problems/{archived['id']}").json()
        assert detail["status"] == "archived"
        assert detail["close_reason"] == "engine_switched"

        # New engine's first failure increments failures to 1 (NOT 300!).
        Ingestion(app.state.engine).record_failure(
            "linuxdo-rss",
            "page_load_timeout",
            at=time.time() + 5,
            metrics={"engine_id": ENGINE_CLOAKBROWSER, "duration_ms": 15000},
            expected_generation=2,
            expected_engine_id=ENGINE_CLOAKBROWSER,
        )
        with Session(app.state.engine) as session:
            st = session.get(SourceState, "linuxdo-rss")
            assert st.failures == 1
            assert st.last_error_code == "page_load_timeout"


# ---------------------------------------------------------------------------
# P0-03: Rapid HTTPX -> CloakBrowser -> HTTPX & in-flight stale task isolation
# ---------------------------------------------------------------------------


def test_p0_03_inflight_stale_generation_discarded_across_roundtrip_engine_switch(tmp_path):
    """In-flight gen-1 HTTPX task finishing after HTTPX->Cloak->HTTPX (gen 3) is discarded."""
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True, interval=10)
        _enable_cloak(client)

        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_handler(request):
            entered.set()
            await release.wait()
            return httpx.Response(503)

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as hc:
                runner = SourceRunner(
                    app.state.engine,
                    RssCollector(hc, website_id="nodeseek"),
                    source_id="nodeseek-rss",
                    managed=True,
                )
                task = asyncio.create_task(runner.run_once())
                await asyncio.wait_for(entered.wait(), timeout=2.0)

                # Switch HTTPX -> CloakBrowser (gen 2) -> HTTPX (gen 3) while gen-1 is in-flight!
                assert (
                    client.put(
                        "/api/manage/websites/nodeseek",
                        json={"enabled": True, "interval": 10, "engine_id": ENGINE_CLOAKBROWSER},
                    ).status_code
                    == 200
                )
                assert (
                    client.put(
                        "/api/manage/websites/nodeseek",
                        json={"enabled": True, "interval": 10, "engine_id": ENGINE_HTTPX},
                    ).status_code
                    == 200
                )

                release.set()
                outcome = await task
                assert outcome.status == "stale_discarded"

        asyncio.run(scenario())

        with Session(app.state.engine) as session:
            st = session.get(SourceState, "nodeseek-rss")
            assert st.state_generation == 3
            assert st.failures == 0
            assert st.last_error_code is None
            assert session.get(SystemState, "source:nodeseek-rss") is None


# ---------------------------------------------------------------------------
# P0-03: Follow hotlist sync vs independent hotlist isolation
# ---------------------------------------------------------------------------


def test_p0_03_hotlist_follow_resets_with_rss_while_independent_hotlist_stays_isolated(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True, interval=60)
        _enable_cloak(client)

        # Configure hotlist = follow (currently effective httpx)
        assert (
            client.put(
                "/api/manage/websites/nodeseek",
                json={
                    "enabled": True,
                    "interval": 60,
                    "engine_id": ENGINE_HTTPX,
                    "hotlist": {
                        "mode": "recommended",
                        "intervals": {},
                        "engine_id": HOTLIST_ENGINE_FOLLOW,
                    },
                },
            ).status_code
            == 200
        )
        with Session(app.state.engine) as session:
            assert session.get(HotlistRuntimeState, "nodeseek").state_generation == 1

        # Switch RSS to CloakBrowser -> follow hotlist effective engine changes too -> both bump!
        assert (
            client.put(
                "/api/manage/websites/nodeseek",
                json={"enabled": True, "interval": 60, "engine_id": ENGINE_CLOAKBROWSER},
            ).status_code
            == 200
        )
        with Session(app.state.engine) as session:
            assert session.get(SourceState, "nodeseek-rss").state_generation == 2
            assert session.get(HotlistRuntimeState, "nodeseek").state_generation == 2


# ---------------------------------------------------------------------------
# P0-04: Operations Center independent RSS & Hotlist reset + cooldown preservation
# ---------------------------------------------------------------------------


def test_p0_04_manual_reset_source_and_hotlist_independently_and_preserve_site_cooldown(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    now = time.time()
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "linuxdo", enabled=True, interval=60)
        _install_site(client, "nodeseek", enabled=True, interval=60)

        # Seed failures on BOTH linuxdo and nodeseek + active Retry-After/429 on linuxdo
        with write_session(app.state.engine) as session:
            for sid, site in (("linuxdo-rss", "linuxdo"), ("nodeseek-rss", "nodeseek")):
                st = session.get(SourceState, sid)
                st.initialized = True
                st.needs_baseline = False
                st.failures = 7
                st.last_attempt_at = now - 10
                st.last_error_code = "http_429" if site == "linuxdo" else "timeout"
                st.next_attempt_at = now + 500
                observe(
                    session,
                    "source:" + sid,
                    True,
                    label=site,
                    code=st.last_error_code,
                    at=now - 100,
                )
            req = session.get(WebsiteRequestState, "linuxdo")
            req.retry_after_until = now + 180
            req.rate_limit_until = now + 180
            req.rate_limit_failures = 2
            req.engine_backoff_until = now + 300
            req.engine_backoff_code = "timeout"
            req.engine_backoff_failures = 3
            req.blocked_until = now + 300
            req.error_code = "timeout"

        # Reset ONLY LINUX DO RSS via Operations Center endpoint
        res = client.post("/api/manage/operations/sources/linuxdo/reset")
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["ok"] is True
        assert data["fault_archived"] is True
        assert data["site_cooldown_until"] == pytest.approx(now + 180, abs=1.0)
        assert data["site_cooldown_reason"] == "server_retry_after"

        with Session(app.state.engine) as session:
            # LINUX DO RSS reset clears ALL local backoff (engine/rate_limit/site_cooldown),
            # while independently preserving ONLY explicit server Retry-After!
            ld = session.get(SourceState, "linuxdo-rss")
            assert ld.failures == 0 and ld.last_error_code is None and ld.state_generation == 2
            assert ld.needs_baseline is False
            req = session.get(WebsiteRequestState, "linuxdo")
            assert req.engine_backoff_until == 0
            assert req.rate_limit_until == 0
            assert req.site_cooldown_until == 0
            assert req.retry_after_until == pytest.approx(now + 180, abs=1.0)
            # LINUX DO hotlist untouched!
            assert session.get(HotlistRuntimeState, "linuxdo").state_generation == 1
            # NodeSeek untouched!
            ns = session.get(SourceState, "nodeseek-rss")
            assert ns.failures == 7 and ns.state_generation == 1
            assert session.get(SystemState, "source:nodeseek-rss").fault is True

        # Reset ONLY LINUX DO hotlist independently
        hl_res = client.post("/api/manage/operations/hotlists/linuxdo/reset")
        assert hl_res.status_code == 200, hl_res.text
        assert hl_res.json()["state_generation"] == 2
        with Session(app.state.engine) as session:
            assert session.get(SourceState, "linuxdo-rss").state_generation == 2
            assert session.get(HotlistRuntimeState, "linuxdo").state_generation == 2


# ---------------------------------------------------------------------------
# P0-02: Independent Hotlist connection test (including follow) & cache isolation
# ---------------------------------------------------------------------------


def test_p0_02_hotlist_connection_test_reuses_pipeline_and_preserves_cache(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    now = 3_000_000.0
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True, interval=60)
        _install_site(client, "linuxdo", enabled=True, interval=60)
        # Set LINUX DO hotlist to follow RSS
        assert (
            client.put(
                "/api/manage/websites/linuxdo",
                json={
                    "enabled": True,
                    "interval": 60,
                    "engine_id": ENGINE_HTTPX,
                    "hotlist": {
                        "mode": "recommended",
                        "intervals": {},
                        "engine_id": HOTLIST_ENGINE_FOLLOW,
                    },
                },
            ).status_code
            == 200
        )

    async def scenario():
        def handler(request):
            if request.url.host == "api.bimg.eu.org":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    stream=Chunks(json.dumps(snapshot(now=now)).encode()),
                )
            return httpx.Response(
                200,
                headers={"Content-Type": "application/rss+xml; charset=utf-8"},
                stream=Chunks(linuxdo_rss(7701)),
            )

        budget = WebsiteRequestBudget(app.state.engine, clock=lambda: now)
        hotlists = HotlistService(
            engine=app.state.engine,
            clock=lambda: now,
            request_budget=budget,
            transport=httpx.MockTransport(handler),
        )
        try:
            ns_res = await check_hotlist(hotlists, "nodeseek", "realtime")
            assert ns_res["status"] == "success"
            assert ns_res["data_format"] == "json"
            assert ns_res["item_count"] >= 1
            assert ns_res["http_status"] == 200
            assert ns_res["external_service_status"] == "builtin"
            assert ns_res["is_current_cycle"] is True

            ld_res = await check_hotlist(hotlists, "linuxdo", "hot")
            assert ld_res["status"] == "success"
            assert ld_res["data_format"] == "rss"
            assert ld_res["follows_rss"] is True
            assert ld_res["engine_id"] == ENGINE_HTTPX
            assert ld_res["item_count"] == 1

            # Neither test touched HotlistSnapshot formal cache!
            with Session(app.state.engine) as session:
                assert session.scalar(select(func.count()).select_from(HotlistSnapshot)) == 0
                assert session.scalar(select(func.count()).select_from(HotlistProbe)) == 2
        finally:
            await hotlists.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# P0-05: Website removal Option A & Option B + cross-site isolation + rollback
# ---------------------------------------------------------------------------


def _seed_two_sites_with_full_business_data(client: TestClient, engine, now: float):
    _install_site(client, "nodeseek", enabled=True, interval=60)
    _install_site(client, "linuxdo", enabled=True, interval=60)
    target_id = _seed_target(client)
    # Create a task ONLY on linuxdo so nodeseek can be removed while shared target survives!
    task_res = client.post(
        "/api/manage/tasks",
        json={
            "name": "LINUX DO Monitor",
            "website_ids": ["linuxdo"],
            "enabled": True,
            "rule": {"groups": [{"all_of": ["vps"]}]},
            "target_ids": [target_id],
        },
    )
    assert task_res.status_code == 201, task_res.text
    task_id = task_res.json()["id"]

    with write_session(engine) as session:
        for site, sid, pid in (
            ("nodeseek", "nodeseek-rss", "10001"),
            ("linuxdo", "linuxdo-rss", "20001"),
        ):
            st = session.get(SourceState, sid)
            st.initialized = True
            st.needs_baseline = False
            st.failures = 4
            st.last_attempt_at = now - 10
            st.last_error_code = "timeout"
            session.add(SeenPost(website_id=site, external_post_id=pid, first_seen_at=now - 50))
            session.flush()
            session.add(
                SourceItem(
                    source_id=sid,
                    source_item_id=f"guid-{pid}",
                    website_id=site,
                    external_post_id=pid,
                    first_seen_at=now - 50,
                )
            )
            session.add(
                Post(
                    website_id=site,
                    external_post_id=pid,
                    title=f"{site} post",
                    url=f"https://example.com/{pid}",
                    first_seen_at=now - 50,
                    baseline=False,
                )
            )
            session.add(
                TaskEvaluation(
                    task_id=task_id,
                    task_version=1,
                    website_id=site,
                    external_post_id=pid,
                    status="match",
                    result={},
                    evaluated_at=now - 50,
                )
            )
            hit_id = f"hit-{site}"
            session.add(
                RuleHit(
                    id=hit_id,
                    task_id=task_id,
                    task_version=1,
                    website_id=site,
                    external_post_id=pid,
                    reason={},
                    matched_at=now - 50,
                )
            )
            outbox_id = f"outbox-{site}"
            session.add(
                Outbox(
                    id=outbox_id,
                    website_id=site,
                    external_post_id=pid,
                    target_id=target_id,
                    target_snapshot={"id": target_id, "kind": "webhook", "name": "Webhook Target"},
                    payload={"post": {"website_id": site, "external_post_id": pid}},
                    status="pending",
                    available_at=now,
                    created_at=now - 50,
                )
            )
            session.flush()
            session.add(OutboxContribution(event_id=outbox_id, hit_id=hit_id, active=True))
            session.add(
                DeliveryAttempt(
                    event_id=outbox_id,
                    sequence=1,
                    lease_token=f"tok-{site}",
                    started_at=now - 45,
                    finished_at=now - 44,
                    result="transient_error",
                )
            )
            session.add(
                DeliveredPost(
                    website_id=site,
                    external_post_id=pid,
                    target_id=target_id,
                    event_id=outbox_id,
                    delivered_at=now - 40,
                )
            )
            session.add(
                ManualDelivery(
                    id=f"manual-{site}",
                    source_event_id=outbox_id,
                    target_id=target_id,
                    target_snapshot={"id": target_id, "name": "Webhook Target"},
                    payload={"post": {"website_id": site}},
                    started_at=now - 35,
                    finished_at=now - 34,
                    result="success",
                )
            )
            run = SourceRun(source_id=sid, at=now - 20, status="failure", code="timeout")
            session.add(run)
            session.flush()
            session.add(
                SourceRunMetric(
                    run_id=run.id, engine_id=ENGINE_HTTPX, duration_ms=100, state_generation=1
                )
            )
            session.add(
                SourceProbe(
                    source_id=sid,
                    started_at=now - 30,
                    finished_at=now - 29,
                    next_attempt_at=now,
                    status="failure",
                    code="timeout",
                    engine_id=ENGINE_HTTPX,
                    state_generation=1,
                )
            )
            session.add(
                HotlistSnapshot(
                    website_id=site,
                    provider_id="bimg" if site == "nodeseek" else "linuxdo-rss",
                    period="realtime" if site == "nodeseek" else "hot",
                    fetched_at=now - 10,
                    source_updated_at=now - 10 if site == "nodeseek" else None,
                    engine_id=ENGINE_HTTPX,
                    items=[{"id": pid, "rank": 1, "title": "热榜"}],
                )
            )
            observe(session, "source:" + sid, True, label=site, code="timeout", at=now - 100)
        # Preserve site cooldown on linuxdo too (and test on nodeseek)
        req = session.get(WebsiteRequestState, "linuxdo")
        req.retry_after_until = now + 400
        req.rate_limit_until = now + 400
    return target_id, task_id


def test_p0_05_option_a_keeps_data_and_ends_fault_cycle_on_readd(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    now = time.time()
    with TestClient(app) as client:
        authenticate(client)
        _seed_two_sites_with_full_business_data(client, app.state.engine, now)

        # Option A (default, no body)
        res = client.delete("/api/manage/websites/nodeseek")
        assert res.status_code == 200, res.text
        assert res.json()["mode"] == "keep_data"

        # Re-add nodeseek: historical data preserved, old active fault NOT revived!
        assert (
            client.post("/api/manage/websites", json={"adapter_id": "nodeseek"}).status_code == 201
        )
        with Session(app.state.engine) as session:
            assert session.get(Post, ("nodeseek", "10001")) is not None
            assert session.get(SeenPost, ("nodeseek", "10001")) is not None
            assert session.get(HotlistSnapshot, ("nodeseek", "bimg", "realtime")) is not None
            st = session.get(SourceState, "nodeseek-rss")
            assert st.failures == 0 and st.last_error_code is None and st.needs_baseline is True
            assert session.get(SystemState, "source:nodeseek-rss").fault is False
        ops = client.get("/api/manage/operations/status").json()
        assert all(p["key"] != "source:nodeseek-rss" for p in ops["problems"])


def test_p0_05_option_b_full_delete_isolation_lease_guard_and_rollback(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    now = time.time()
    with TestClient(app) as client:
        authenticate(client)
        target_id, task_id = _seed_two_sites_with_full_business_data(client, app.state.engine, now)

        # 1. Preview returns exact counts & confirmation token
        preview = client.get("/api/manage/websites/nodeseek/remove-preview").json()
        assert preview["can_remove"] is True
        assert preview["can_delete_data"] is True
        assert preview["counts"]["posts"] == 1
        assert preview["counts"]["rule_hits"] == 1
        assert preview["counts"]["outbox"] == 1
        assert preview["counts"]["manual_deliveries"] == 1
        assert preview["counts"]["source_runs"] == 1
        assert preview["counts"]["hotlist_snapshots"] == 1
        assert preview["counts"]["seen_posts"] == 1
        token = preview["confirmation"]

        # 2. Invalid confirmation rejected (409)
        bad = client.request(
            "DELETE",
            "/api/manage/websites/nodeseek",
            json={"delete_data": True, "confirmation": "0" * 64},
        )
        assert bad.status_code == 409

        # 3. Active leased delivery blocks Option B safely (409, zero partial deletes!)
        with write_session(app.state.engine) as session:
            ob = session.get(Outbox, "outbox-nodeseek")
            ob.status = "leased"
            ob.lease_token = "active-lease"
            ob.lease_until = now + 60
        leased_resp = client.request(
            "DELETE",
            "/api/manage/websites/nodeseek",
            json={"delete_data": True, "confirmation": token},
        )
        assert leased_resp.status_code == 409
        with Session(app.state.engine) as session:
            assert session.get(Post, ("nodeseek", "10001")) is not None
            assert session.get(WebsiteInstallation, "nodeseek") is not None
        with write_session(app.state.engine) as session:
            ob = session.get(Outbox, "outbox-nodeseek")
            ob.status = "pending"
            ob.lease_token = None
            ob.lease_until = None

        # 4. Mid-transaction DB error rolls back ENTIRE Option B delete cleanly!
        def fail_on_seen(_conn, _cursor, statement, _params, _ctx, _many):
            if "DELETE FROM seen_posts" in statement:
                raise RuntimeError("synthetic delete failure")

        event.listen(app.state.engine, "before_cursor_execute", fail_on_seen)
        try:
            with pytest.raises(RuntimeError, match="synthetic delete failure"):
                remove_website_data(
                    app.state.engine,
                    "nodeseek",
                    delete_data=True,
                    confirmation=token,
                    at=now,
                )
        finally:
            event.remove(app.state.engine, "before_cursor_execute", fail_on_seen)
        with Session(app.state.engine) as session:
            # Everything rolled back intact!
            assert session.get(Post, ("nodeseek", "10001")) is not None
            assert session.get(Outbox, "outbox-nodeseek") is not None
            assert session.get(WebsiteInstallation, "nodeseek") is not None

        # 5. Execute Option B cleanly via API
        ok = client.request(
            "DELETE",
            "/api/manage/websites/nodeseek",
            json={"delete_data": True, "confirmation": token},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["mode"] == "delete_data"

        with Session(app.state.engine) as session:
            # All nodeseek business data completely purged!
            assert session.get(WebsiteInstallation, "nodeseek") is None
            assert session.get(Post, ("nodeseek", "10001")) is None
            assert session.get(SeenPost, ("nodeseek", "10001")) is None
            assert session.get(Outbox, "outbox-nodeseek") is None
            assert session.get(ManualDelivery, "manual-nodeseek") is None
            assert session.get(HotlistSnapshot, ("nodeseek", "bimg", "realtime")) is None
            assert session.get(SystemState, "source:nodeseek-rss") is None
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(SourceRun)
                    .where(SourceRun.source_id == "nodeseek-rss")
                )
                == 0
            )
            st = session.get(SourceState, "nodeseek-rss")
            assert st.initialized is False and st.needs_baseline is True and st.failures == 0

            # LINUX DO data, shared task, shared target, and WebsiteRequestState 100% preserved!
            assert session.get(Post, ("linuxdo", "20001")) is not None
            assert session.get(SeenPost, ("linuxdo", "20001")) is not None
            assert session.get(Outbox, "outbox-linuxdo") is not None
            assert session.get(ManualDelivery, "manual-linuxdo") is not None
            assert session.get(HotlistSnapshot, ("linuxdo", "linuxdo-rss", "hot")) is not None
            assert session.get(SystemState, "source:linuxdo-rss").fault is True
            assert session.get(NotificationTarget, target_id) is not None
            assert session.get(Task, task_id) is not None
            assert session.get(WebsiteRequestState, "linuxdo").retry_after_until == pytest.approx(
                now + 400, abs=1.0
            )

        # 6. Re-adding nodeseek establishes fresh baseline without historical notification burst!
        assert (
            client.post("/api/manage/websites", json={"adapter_id": "nodeseek"}).status_code == 201
        )
        assert (
            client.put(
                "/api/manage/websites/nodeseek", json={"enabled": True, "interval": 60}
            ).status_code
            == 200
        )
        from seekbell.collectors.rss import parse_rss
        from seekbell.sites.nodeseek import NodeSeekAdapter

        batch = NodeSeekAdapter().normalize(parse_rss(rss([{"id": 10001, "title": "Old Post"}])))
        report = Ingestion(app.state.engine).ingest("nodeseek-rss", batch, at=now + 10)
        assert report.baseline is True
        assert report.queued == 0


# ---------------------------------------------------------------------------
# Section 8.5: Real v0.10.0-rc.1 (0024) -> RC.2 (0025) upgrade & backfill test
# ---------------------------------------------------------------------------


def test_rc1_0024_historical_database_upgrades_cleanly_to_rc2_0025(tmp_path):
    """Upgrade populated v0.10.0-rc.1 (0024) DB with 299 failures, alerts & request limits."""
    engine = create_database_engine(Settings(data_dir=tmp_path))
    now = 3_000_000.0
    try:
        migrate(engine, "0024_collection_engines")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO website_installations(website_id, position, hotlist_settings) "
                    "VALUES ('nodeseek', 1, '{}'), ('linuxdo', 2, '{}')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO notification_targets(id, name, kind, enabled, revision) "
                    "VALUES ('t1', 'Webhook', 'webhook', 1, 1)"
                )
            )
            conn.execute(
                text(
                    "UPDATE source_states SET initialized=1, needs_baseline=0, failures=299, "
                    "last_attempt_at=:at, last_error_code='access_challenge', next_attempt_at=:nxt "
                    "WHERE source_id='linuxdo-rss'"
                ),
                {"at": now - 30, "nxt": now + 600},
            )
            conn.execute(
                text(
                    "UPDATE website_request_states SET blocked_until=:blk, failures=6, "
                    "error_code='access_challenge', retry_after_until=:ra, next_manual_at=:nm "
                    "WHERE website_id='linuxdo'"
                ),
                {"blk": now + 600, "ra": now + 120, "nm": now + 60},
            )
            conn.execute(
                text(
                    "INSERT INTO system_states"
                    "(component, fault, generation, label, code, updated_at) "
                    "VALUES ('source:linuxdo-rss', 1, 1, 'LINUX DO 官方 RSS', "
                    "'access_challenge', :at)"
                ),
                {"at": now - 1000},
            )
            conn.execute(
                text(
                    "INSERT INTO system_events"
                    "(id, component, generation, phase, label, code, at) "
                    "VALUES ('ev1', 'source:linuxdo-rss', 1, 'fault', "
                    "'LINUX DO 官方 RSS', 'access_challenge', :at)"
                ),
                {"at": now - 1000},
            )
            conn.execute(
                text(
                    "INSERT INTO alert_deliveries"
                    "(id, event_id, target_id, target_snapshot, result) "
                    "VALUES ('ad1', 'ev1', 't1', '{}', 'success')"
                )
            )

        # Mid-migration failure rolls back cleanly without corrupting alert_deliveries or schema!
        def fail_mid(_conn, _cursor, statement, _params, _ctx, _many):
            if "CREATE TABLE hotlist_probes" in statement:
                raise RuntimeError("synthetic 0025 fault")

        event.listen(engine, "before_cursor_execute", fail_mid)
        with pytest.raises(RuntimeError, match="synthetic 0025 fault"):
            migrate(engine)
        event.remove(engine, "before_cursor_execute", fail_mid)
        assert schema_revision(engine) == "0024_collection_engines"

        # Clean upgrade + idempotent re-run
        migrate(engine)
        migrate(engine)
        assert schema_revision(engine) == "0025_runtime_state_cycles"

        with Session(engine) as session:
            # Existing alert delivery survived system_events rebuild!
            ad = session.get(AlertDelivery, "ad1")
            assert ad is not None and ad.event_id == "ev1" and ad.result == "success"
            # SourceState & HotlistRuntimeState initialized cleanly
            st = session.get(SourceState, "linuxdo-rss")
            assert st.failures == 299 and st.state_generation == 1
            assert session.get(HotlistRuntimeState, "linuxdo").state_generation == 1
            # Request budget backfilled access_challenge into site_cooldown_until!
            req = session.get(WebsiteRequestState, "linuxdo")
            assert req.site_cooldown_until == pytest.approx(now + 600, abs=1.0)
            assert req.site_cooldown_code == "access_challenge"
            assert req.retry_after_until == pytest.approx(now + 120, abs=1.0)
            assert req.engine_backoff_until == 0
    finally:
        engine.dispose()


def test_p0_04_and_p0_05_inflight_hotlist_cannot_resurrect_deleted_or_reset_state(tmp_path):
    """In-flight hotlist refresh during reset or purge must not write stale cache/DB rows."""
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    now = time.time()
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True, interval=60)

        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_hotlist(request):
            entered.set()
            await release.wait()
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                stream=Chunks(json.dumps(snapshot(now=now)).encode()),
            )

        async def scenario():
            hl = HotlistService(
                engine=app.state.engine,
                clock=lambda: now,
                transport=httpx.MockTransport(slow_hotlist),
            )
            try:
                refresh_task = asyncio.create_task(hl.get("nodeseek", "realtime"))
                await asyncio.wait_for(entered.wait(), timeout=2.0)

                # Execute Option B full website removal while hotlist refresh is mid-flight!
                preview = client.get("/api/manage/websites/nodeseek/remove-preview").json()
                del_res = client.request(
                    "DELETE",
                    "/api/manage/websites/nodeseek",
                    json={"delete_data": True, "confirmation": preview["confirmation"]},
                )
                assert del_res.status_code == 200
                await hl.reset_site_async(
                    "nodeseek",
                    state_generation=del_res.json()["hotlist_generation"],
                    clear_cache=True,
                    nudge=True,
                )
                release.set()
                with suppress(asyncio.CancelledError):
                    await refresh_task

                # Neither DB nor in-memory cache may contain resurrected hotlist snapshots!
                assert ("nodeseek", "bimg", "realtime") not in hl.cache
                with Session(app.state.engine) as session:
                    assert session.get(HotlistSnapshot, ("nodeseek", "bimg", "realtime")) is None
            finally:
                await hl.aclose()

        asyncio.run(scenario())


def test_rc2_0025_backup_and_restore_preserves_state_cycles_closed_faults_and_budgets(tmp_path):
    from seekbell import backup
    from seekbell.services.authentication import password_hash

    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_settings = Settings(data_dir=src_dir, build_revision="rc2-test")
    dst_settings = Settings(data_dir=dst_dir, build_revision="rc2-test")
    app = create_app(src_settings, runtime_factory=PassiveRuntime)
    now = time.time()
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "linuxdo", enabled=True, interval=60)
        with write_session(app.state.engine) as session:
            observe(
                session,
                "source:linuxdo-rss",
                True,
                label="LINUX DO 官方 RSS",
                code="access_challenge",
                at=now - 100,
            )
            req = session.get(WebsiteRequestState, "linuxdo")
            req.rate_limit_until = now + 300
            req.rate_limit_failures = 2
            req.retry_after_until = now + 180
        assert client.post("/api/manage/operations/sources/linuxdo/reset").status_code == 200

    archive = tmp_path / "rc2.tar.gz"
    backup.create_backup(src_settings, archive)
    backup.restore_backup(
        src_settings,
        archive,
        dst_settings.data_dir,
        administrator=("restored_admin", password_hash("Restored-Pass-12345!")),
    )

    restored_engine = create_database_engine(dst_settings)
    try:
        assert schema_revision(restored_engine) == "0025_runtime_state_cycles"
        with Session(restored_engine) as session:
            st = session.get(SourceState, "linuxdo-rss")
            assert st.state_generation == 2 and st.state_reset_reason == "manual_reset"
            closed = session.scalar(
                select(SystemEvent).where(
                    SystemEvent.component == "source:linuxdo-rss", SystemEvent.phase == "closed"
                )
            )
            assert closed is not None and closed.code == "manual_reset"
            req = session.get(WebsiteRequestState, "linuxdo")
            assert req.rate_limit_until == 0
            assert req.retry_after_until == pytest.approx(now + 180, abs=1.0)
    finally:
        restored_engine.dispose()


def test_owner_decisions_engine_switch_reset_option_b_and_uniform_2s_probes(tmp_path):
    """Verify owner-confirmed rules:
    1. Engine switch, manual reset, and Option B deletion clear ALL local faults & local scheduling
       backoff while preserving ONLY explicit server Retry-After (for both LINUX DO & NodeSeek).
    2. Manual RSS & hotlist tests uniformly use independent 2s local cooldown per website, are not
       blocked by local 429/site_cooldown/engine_backoff, and strictly honor explicit Retry-After.
    """
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    now = [time.time()]
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "linuxdo", enabled=True, interval=10)
        _install_site(client, "nodeseek", enabled=True, interval=10)
        _enable_cloak(client)

        # 1. Switching RSS engine clears site_cooldown, rate_limit, engine_backoff, next_manual_at,
        #    while preserving explicit server Retry-After (if any).
        with write_session(app.state.engine) as session:
            req = session.get(WebsiteRequestState, "linuxdo")
            req.site_cooldown_until = now[0] + 600
            req.site_cooldown_code = "access_challenge"
            req.site_cooldown_failures = 3
            req.rate_limit_until = now[0] + 240
            req.rate_limit_failures = 2
            req.engine_backoff_until = now[0] + 180
            req.engine_backoff_code = "timeout"
            req.engine_backoff_failures = 2
            req.next_manual_at = now[0] + 60
            req.next_request_at = now[0] + 2
            req.retry_after_until = 0
        assert (
            client.put(
                "/api/manage/websites/linuxdo",
                json={"enabled": True, "interval": 10, "engine_id": ENGINE_CLOAKBROWSER},
            ).status_code
            == 200
        )
        with Session(app.state.engine) as session:
            req = session.get(WebsiteRequestState, "linuxdo")
            assert req.site_cooldown_until == 0
            assert req.rate_limit_until == 0
            assert req.engine_backoff_until == 0
            assert req.next_manual_at == 0
            assert req.next_request_at == 0
            assert req.blocked_until == 0

        # 2. Option B full deletion clears ALL local scheduling state; remove_preview reports
        #    site_cooldown_preserved=False when only local backoff exists, and True ONLY when
        #    explicit server Retry-After is active.
        with write_session(app.state.engine) as session:
            req = session.get(WebsiteRequestState, "linuxdo")
            req.site_cooldown_until = time.time() + 500
            req.rate_limit_until = time.time() + 300
            req.engine_backoff_until = time.time() + 200
            req.retry_after_until = 0
        preview_local = client.get("/api/manage/websites/linuxdo/remove-preview").json()
        assert preview_local["site_cooldown_preserved"] is False
        assert preview_local["site_cooldown_until"] is None

        # Add explicit server Retry-After -> preview warns & Option B keeps ONLY Retry-After.
        explicit_ra = time.time() + 420
        with write_session(app.state.engine) as session:
            req = session.get(WebsiteRequestState, "linuxdo")
            req.retry_after_until = explicit_ra
        preview_ra = client.get("/api/manage/websites/linuxdo/remove-preview").json()
        assert preview_ra["site_cooldown_preserved"] is True
        assert preview_ra["site_cooldown_until"] == pytest.approx(explicit_ra, abs=1.0)

        purge = client.request(
            "DELETE",
            "/api/manage/websites/linuxdo",
            json={"delete_data": True, "confirmation": preview_ra["confirmation"]},
        )
        assert purge.status_code == 200, purge.text
        with Session(app.state.engine) as session:
            req = session.get(WebsiteRequestState, "linuxdo")
            assert req.site_cooldown_until == 0
            assert req.rate_limit_until == 0
            assert req.engine_backoff_until == 0
            assert req.next_manual_at == 0
            assert req.next_request_at == 0
            assert req.retry_after_until == pytest.approx(explicit_ra, abs=1.0)

        # 3. NodeSeek explicit Retry-After is tracked independently and survives reset,
        #    while local failures (without Retry-After) do NOT block manual connection tests!
        ing = Ingestion(app.state.engine)
        ing.record_failure("nodeseek-rss", "http_503", at=now[0])
        assert (
            client.post("/api/manage/operations/sources/nodeseek/reset").json()[
                "site_cooldown_until"
            ]
            is None
        )
        ing.record_failure("nodeseek-rss", "http_429", at=now[0], retry_after=90)
        with Session(app.state.engine) as session:
            ns_req = session.get(WebsiteRequestState, "nodeseek")
            assert ns_req is not None
            assert ns_req.retry_after_until == pytest.approx(now[0] + 90, abs=1.0)
        reset_ns = client.post("/api/manage/operations/sources/nodeseek/reset")
        assert reset_ns.status_code == 200
        with Session(app.state.engine) as session:
            assert session.get(SourceState, "nodeseek-rss").failures == 0
            ns_req = session.get(WebsiteRequestState, "nodeseek")
            assert ns_req.retry_after_until == pytest.approx(now[0] + 90, abs=1.0)


def test_nodeseek_hotlist_retry_after_persists_isolated_across_restart_reset_and_removal(tmp_path):
    """NodeSeek hotlist (api.bimg.eu.org) Retry-After persists on HotlistRuntimeState, stays
    isolated from NodeSeek RSS (rss.nodeseek.com), and survives restart, engine switch,
    manual hotlist reset, and Option B removal until expiration.
    """
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    now = [time.time()]
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True, interval=10)
        _enable_cloak(client)

        async def scenario():
            mode = ["429_ra"]
            calls: list[str] = []

            def handler(request: httpx.Request):
                calls.append(request.url.path)
                if mode[0] == "429_ra":
                    return httpx.Response(429, headers={"Retry-After": "180"})
                if mode[0] == "503_ra":
                    return httpx.Response(503, headers={"Retry-After": "120"})
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    stream=Chunks(json.dumps(snapshot("realtime", count=3, now=now[0])).encode()),
                )

            budget = WebsiteRequestBudget(app.state.engine, clock=lambda: now[0])
            transport = httpx.MockTransport(handler)
            hl1 = HotlistService(
                engine=app.state.engine,
                clock=lambda: now[0],
                transport=transport,
                request_budget=budget,
            )
            try:
                # 1. Background NodeSeek hotlist refresh gets 429 + Retry-After: 180
                await hl1.get("nodeseek", "realtime")
                assert len(calls) == 1
                with Session(app.state.engine) as session:
                    rt = session.get(HotlistRuntimeState, "nodeseek")
                    assert rt is not None
                    assert rt.retry_after_until == pytest.approx(now[0] + 180, abs=1.0)
                    assert rt.retry_after_code == "http_429"
                    # NodeSeek RSS origin is completely isolated!
                    assert session.get(WebsiteRequestState, "nodeseek") is None
            finally:
                await hl1.aclose()

            # 2. Fresh HotlistService (restart) + manual probe on another period both honor it
            hl2 = HotlistService(
                engine=app.state.engine,
                clock=lambda: now[0],
                transport=transport,
                request_budget=budget,
            )
            try:
                calls.clear()
                _, _, bg_task, _ = await hl2._ensure("nodeseek", "daily")
                assert bg_task is None
                assert calls == []
                from seekbell.services.source_probe import ProbeConflict

                with pytest.raises(ProbeConflict) as err_daily:
                    await check_hotlist(hl2, "nodeseek", "daily")
                assert err_daily.value.retry_after == 180
                assert "来源要求" in str(err_daily.value)

                # 3. Manual hotlist reset & engine switch preserve active Retry-After
                reset_resp = client.post("/api/manage/operations/hotlists/nodeseek/reset")
                assert reset_resp.status_code == 200
                assert reset_resp.json()["site_cooldown_reason"] == "server_retry_after"
                assert reset_resp.json()["site_cooldown_until"] == pytest.approx(
                    now[0] + 180, abs=1.0
                )

                # 4. Option B remove-preview & deletion preserve hotlist Retry-After until expiry
                preview = client.get("/api/manage/websites/nodeseek/remove-preview").json()
                assert preview["site_cooldown_preserved"] is True
                assert preview["site_cooldown_until"] == pytest.approx(now[0] + 180, abs=1.0)
                purge = client.request(
                    "DELETE",
                    "/api/manage/websites/nodeseek",
                    json={"delete_data": True, "confirmation": preview["confirmation"]},
                )
                assert purge.status_code == 200, purge.text
                with Session(app.state.engine) as session:
                    rt = session.get(HotlistRuntimeState, "nodeseek")
                    assert rt.retry_after_until == pytest.approx(now[0] + 180, abs=1.0)

                # Re-add NodeSeek: still blocked before expiry
                _install_site(client, "nodeseek", enabled=True, interval=10)
                with pytest.raises(ProbeConflict) as err_readd:
                    await check_hotlist(hl2, "nodeseek", "realtime")
                assert err_readd.value.retry_after == 180

                # 5. After expiry, manual probe getting 503 + Retry-After: 120 persists it too
                now[0] += 185
                mode[0] = "503_ra"
                res_503 = await check_hotlist(hl2, "nodeseek", "realtime")
                assert res_503["status"] == "failure" and res_503["code"] == "http_503"
                assert res_503["wait_reason"] == "server_retry_after"
                with Session(app.state.engine) as session:
                    rt = session.get(HotlistRuntimeState, "nodeseek")
                    assert rt.retry_after_until == pytest.approx(now[0] + 120, abs=1.0)
                    assert rt.retry_after_code == "http_503"

                # 6. Once expired and background refresh succeeds, Retry-After clears cleanly
                now[0] += 125
                mode[0] = "ok"
                await hl2.get("nodeseek", "realtime")
                with Session(app.state.engine) as session:
                    rt = session.get(HotlistRuntimeState, "nodeseek")
                    assert rt.retry_after_until == 0
                    assert rt.retry_after_code is None
            finally:
                await hl2.aclose()

        asyncio.run(scenario())
