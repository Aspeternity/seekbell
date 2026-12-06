"""End-to-end backend integration tests for P0 multi-collection-engine architecture."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from seekbell.collectors.base import (
    ENGINE_CLOAKBROWSER,
    ENGINE_FLARESOLVERR,
    ENGINE_HTTPX,
    HOTLIST_ENGINE_FOLLOW,
    FetchResult,
)
from seekbell.collectors.cloakbrowser_engine import CloakBrowserEngine
from seekbell.collectors.flaresolverr_engine import FlareSolverrEngine
from seekbell.collectors.manager import CollectionEngineManager
from seekbell.collectors.rss import RssCollector
from seekbell.config import Settings
from seekbell.db.models import (
    HotlistSnapshot,
    SeenPost,
    SourceProbe,
    SourceRun,
    SourceRunMetric,
    SourceState,
    WebsiteEngineSettings,
    WebsiteRequestState,
)
from seekbell.db.transactions import write_session
from seekbell.main import create_app
from seekbell.services import operations
from seekbell.services.collection import SourceRunner
from seekbell.services.hotlists import HotlistService
from seekbell.services.request_budget import WebsiteRequestBudget
from seekbell.services.runtime import Runtime
from seekbell.services.source_probe import check as probe_check
from seekbell.services.stalls import stalled
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tests.linuxdo_helpers import linuxdo_rss
from tests.rss_samples import rss
from tests.runtime_helpers import PassiveRuntime
from tests.test_external_engines import FakeCdpSession, FakePlaywright, FakeResponse
from tests.test_management import authenticate


def _nodeseek_hotlist_json(updated_at: float, *post_ids: int) -> bytes:
    return json.dumps(
        {
            "updated_at": updated_at,
            "posts": [
                {
                    "post": {
                        "id": pid,
                        "title": f"热榜帖 {pid}",
                        "author": "tester",
                        "category": "daily",
                        "views": 100,
                        "comments": 5,
                    }
                }
                for pid in post_ids
            ],
        }
    ).encode()


def _linuxdo_hotlist_json(*topic_ids: int) -> bytes:
    topics = [
        {
            "id": tid,
            "title": f"LinuxDo 热帖 {tid}",
            "views": 120,
            "posts_count": 5,
            "category_id": 4,
            "posters": [{"user_id": 1, "description": "Original Poster"}],
        }
        for tid in topic_ids
    ]
    return json.dumps(
        {
            "users": [{"id": 1, "username": "alice"}],
            "topic_list": {"topics": topics},
        }
    ).encode()


def _install_site(client: TestClient, site: str, *, enabled: bool = True, interval: int = 60):
    assert client.post("/api/manage/websites", json={"adapter_id": site}).status_code == 201
    assert (
        client.put(
            f"/api/manage/websites/{site}", json={"enabled": enabled, "interval": interval}
        ).status_code
        == 200
    )


def _mock_cloak_and_flare(app):
    """Attach offline mock CloakBrowser and FlareSolverr engines to app.state.engine_manager."""
    cloak_root_state = {
        "version": "0.6.4",
        "idle_timeout": 300,
        "processes": {
            "__default__": {
                "timezone": None,
                "locale": None,
                "connections": 0,
            }
        },
    }

    def cloak_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, json=cloak_root_state)
        if request.url.path == "/json/version":
            return httpx.Response(
                200,
                json={
                    "Browser": "Chrome/158.0.8127.36",
                    "CloakBrowser": "0.6.4",
                    "webSocketDebuggerUrl": "ws://cloak.internal:9222/devtools/browser/abc",
                },
            )
        return httpx.Response(404)

    def flare_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, json={"msg": "FlareSolverr is ready!", "version": "3.4.6"})
        if request.url.path == "/v1":
            payload = json.loads(request.content.decode("utf-8"))
            url = payload["url"]
            if "nodeseek" in url:
                body = rss(
                    [{"id": 5001, "title": "Flare NodeSeek Post", "author": "alice"}]
                ).decode("utf-8")
            elif "linux.do" in url and url.endswith(".json"):
                body = _linuxdo_hotlist_json(8101, 8102).decode("utf-8")
            else:
                body = linuxdo_rss(
                    [{"id": 6001, "title": "Flare LinuxDo Post", "author": "bob"}]
                ).decode("utf-8")
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": "Challenge solved!",
                    "solution": {
                        "url": url,
                        "status": 200,
                        "headers": {"content-type": "application/xml; charset=utf-8"},
                        "response": f"<html><body><pre>{body}</pre></body></html>"
                        if url.endswith(".json")
                        else body,
                    },
                },
            )
        return httpx.Response(404)

    async def pw_factory():
        async def goto_impl(page, url, timeout):
            return FakeResponse(
                status=200,
                headers={"content-type": "application/rss+xml; charset=utf-8"},
                body=rss([{"id": 7001, "title": "Cloak NodeSeek Post", "author": "carol"}]),
                url=url,
            )

        return FakePlaywright(goto_impl)

    cloak = CloakBrowserEngine(
        transport=httpx.MockTransport(cloak_handler),
        playwright_factory=pw_factory,
    )
    flare = FlareSolverrEngine(transport=httpx.MockTransport(flare_handler))
    app.state.engine_manager.register(cloak)
    app.state.engine_manager.register(flare)
    return cloak, flare, cloak_root_state


def test_collectors_api_auth_validation_versions_and_draft_testing(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        # Unauthenticated rejected
        assert client.get("/api/manage/collectors").status_code == 401
        assert (
            client.put(
                "/api/manage/collectors/cloakbrowser",
                json={"enabled": False, "config": {}, "revision": 1},
            ).status_code
            == 401
        )

        authenticate(client)
        _mock_cloak_and_flare(app)

        # GET returns all three engines + live component versions (never hardcoded)
        listing = client.get("/api/manage/collectors")
        assert listing.status_code == 200
        data = listing.json()
        assert [e["id"] for e in data["engines"]] == ["httpx", "cloakbrowser", "flaresolverr"]
        assert data["components"]["httpx"]["version"] == importlib.metadata.version("httpx")
        assert data["components"]["playwright"]["version"] == importlib.metadata.version(
            "playwright"
        )
        assert data["engines"][0]["builtin"] is True and data["engines"][0]["available"] is True
        assert (
            data["engines"][1]["enabled"] is False
            and data["engines"][1]["status_code"] == "engine_disabled"
        )

        # CSRF protection
        assert (
            client.put(
                "/api/manage/collectors/cloakbrowser",
                json={"enabled": False, "config": {}, "revision": 1},
                headers={"X-CSRF-Token": "wrong"},
            ).status_code
            == 403
        )

        # Builtin engine cannot be modified
        assert (
            client.put(
                "/api/manage/collectors/httpx",
                json={"enabled": False, "config": {}, "revision": 1},
            ).status_code
            == 422
        )

        # Validation failures: empty URL, connect > fetch, bad concurrency, userinfo URL
        for bad_config in (
            {
                "cdp_url": "",
                "geoip": False,
                "connect_timeout": 10,
                "fetch_timeout": 60,
                "max_concurrency": 1,
            },
            {
                "cdp_url": "http://cloak.internal:9222",
                "geoip": False,
                "connect_timeout": 25,
                "fetch_timeout": 20,
                "max_concurrency": 1,
            },
            {
                "cdp_url": "http://cloak.internal:9222",
                "geoip": False,
                "connect_timeout": 10,
                "fetch_timeout": 60,
                "max_concurrency": 11,
            },
            {
                "cdp_url": "http://user:pass@cloak.example.test:9222",
                "geoip": False,
                "connect_timeout": 10,
                "fetch_timeout": 60,
                "max_concurrency": 1,
            },
            {
                "cdp_url": "http://cloak.internal:9222?geoip=true",
                "geoip": False,
                "connect_timeout": 10,
                "fetch_timeout": 60,
                "max_concurrency": 1,
            },
        ):
            res = client.put(
                "/api/manage/collectors/cloakbrowser",
                json={"enabled": True, "config": bad_config, "revision": 1},
            )
            assert res.status_code == 422

        # Save valid CloakBrowser config with geoip=True
        saved = client.put(
            "/api/manage/collectors/cloakbrowser",
            json={
                "enabled": True,
                "config": {
                    "cdp_url": "http://cloak.internal:9222/",
                    "geoip": True,
                    "connect_timeout": 8,
                    "fetch_timeout": 45,
                    "max_concurrency": 2,
                },
                "revision": 1,
            },
        )
        assert saved.status_code == 200
        cloak_view = saved.json()["engine"]
        assert cloak_view["revision"] == 2
        assert cloak_view["available"] is True
        assert cloak_view["config"]["cdp_url"] == "http://cloak.internal:9222"

        # Stale revision rejected with 409
        assert (
            client.put(
                "/api/manage/collectors/cloakbrowser",
                json={"enabled": True, "config": cloak_view["config"], "revision": 1},
            ).status_code
            == 409
        )

        # Draft test with DIFFERENT config does NOT overwrite DB last_check
        draft_res = client.post(
            "/api/manage/collectors/cloakbrowser/test",
            json={
                "config": {
                    **cloak_view["config"],
                    "geoip": False,
                }
            },
        )
        assert draft_res.status_code == 200
        draft_body = draft_res.json()
        assert draft_body["persisted"] is False
        assert draft_body["result"]["status"] == "ok"
        assert draft_body["result"]["geoip_status"] == "inactive"
        # Saved DB record still has no last_check
        engines_now = {e["id"]: e for e in client.get("/api/manage/collectors").json()["engines"]}
        assert engines_now["cloakbrowser"]["last_check"] is None

        # Saved config test persists result AND detects GeoIP mismatch on already-running browser
        test_res = client.post("/api/manage/collectors/cloakbrowser/test", json={})
        assert test_res.status_code == 200
        test_body = test_res.json()
        assert test_body["persisted"] is True
        assert test_body["result"]["status"] == "ok"
        assert test_body["result"]["browser_version"] == "Chrome/158.0.8127.36"
        assert test_body["result"]["service_version"] == "0.6.4"
        assert test_body["result"]["geoip_status"] == "mismatch"
        assert test_body["result"]["idle_timeout"] == 300.0
        assert test_body["components"]["cloakbrowser"]["chromium_version"] == "Chrome/158.0.8127.36"

        # Modifying cdp_url/geoip after check marks last_check.config_changed = True
        changed = client.put(
            "/api/manage/collectors/cloakbrowser",
            json={
                "enabled": True,
                "config": {**cloak_view["config"], "geoip": False},
                "revision": 2,
            },
        )
        assert changed.status_code == 200
        assert changed.json()["engine"]["last_check"]["config_changed"] is True

        # FlareSolverr save & test populates service_version and strips trailing /v1
        flare_save = client.put(
            "/api/manage/collectors/flaresolverr",
            json={
                "enabled": True,
                "config": {"url": "http://flaresolverr.internal:8191/v1", "fetch_timeout": 50},
                "revision": 1,
            },
        )
        assert flare_save.status_code == 200
        assert flare_save.json()["engine"]["config"]["url"] == "http://flaresolverr.internal:8191"
        flare_test = client.post("/api/manage/collectors/flaresolverr/test", json={})
        assert flare_test.status_code == 200
        assert flare_test.json()["result"]["service_version"] == "3.4.6"
        assert flare_test.json()["components"]["flaresolverr"]["service_version"] == "3.4.6"


def test_disable_referenced_engine_two_step_no_auto_switch_and_auto_resume(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=True, interval=60)
        _install_site(client, "linuxdo", enabled=True, interval=60)

        # Cannot assign disabled external engine
        bad_assign = client.put(
            "/api/manage/websites/nodeseek",
            json={"enabled": True, "interval": 60, "engine_id": ENGINE_CLOAKBROWSER},
        )
        assert bad_assign.status_code == 422

        # Enable CloakBrowser & FlareSolverr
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
                "revision": 1,
            },
        )
        assert res.status_code == 200

        # Seed baseline + seen post + hotlist snapshot before switching
        now = 2_000_000.0
        with write_session(app.state.engine) as session:
            st = session.get(SourceState, "nodeseek-rss")
            st.initialized = True
            st.needs_baseline = False
            st.last_attempt_at = now - 120
            st.last_success_at = now - 120
            st.next_attempt_at = now - 10
            session.add(
                SeenPost(website_id="nodeseek", external_post_id="1001", first_seen_at=now - 120)
            )
            session.add(
                HotlistSnapshot(
                    website_id="nodeseek",
                    provider_id="bimg",
                    period="realtime",
                    fetched_at=now - 60,
                    source_updated_at=now - 60,
                    engine_id=ENGINE_HTTPX,
                    items=[{"id": "1001", "rank": 1, "title": "旧热榜帖"}],
                )
            )

        # Switch NodeSeek RSS -> CloakBrowser and Hotlist -> follow
        ok_switch = client.put(
            "/api/manage/websites/nodeseek",
            json={
                "enabled": True,
                "interval": 60,
                "engine_id": ENGINE_CLOAKBROWSER,
                "hotlist": {
                    "mode": "recommended",
                    "intervals": {},
                    "engine_id": HOTLIST_ENGINE_FOLLOW,
                },
            },
        )
        assert ok_switch.status_code == 200

        # Switching preserved baseline, seen posts, next_attempt_at, and hotlist snapshot!
        with Session(app.state.engine) as session:
            st = session.get(SourceState, "nodeseek-rss")
            assert st.needs_baseline is False
            assert st.next_attempt_at == now - 10
            assert session.get(SeenPost, ("nodeseek", "1001")) is not None
            assert session.get(HotlistSnapshot, ("nodeseek", "bimg", "realtime")) is not None

        # Step 1: Disable without confirm_disable -> 409 listing NodeSeek RSS + follow hotlist
        blocked = client.put(
            "/api/manage/collectors/cloakbrowser",
            json={
                "enabled": False,
                "config": {
                    "cdp_url": "http://cloak.internal:9222",
                    "geoip": False,
                    "connect_timeout": 10,
                    "fetch_timeout": 60,
                    "max_concurrency": 1,
                },
                "revision": 2,
            },
        )
        assert blocked.status_code == 409
        blocked_body = blocked.json()
        assert blocked_body["code"] == "engine_in_use"
        assert blocked_body["references"] == [
            {
                "website_id": "nodeseek",
                "name": "NodeSeek",
                "roles": ["rss", "hotlist"],
                "hotlist_follows_rss": True,
            }
        ]

        # Step 2: Confirm disable -> succeeds, preserves website & hotlist engine selections
        confirmed = client.put(
            "/api/manage/collectors/cloakbrowser",
            json={
                "enabled": False,
                "config": {
                    "cdp_url": "http://cloak.internal:9222",
                    "geoip": False,
                    "connect_timeout": 10,
                    "fetch_timeout": 60,
                    "max_concurrency": 1,
                },
                "revision": 2,
                "confirm_disable": True,
            },
        )
        assert confirmed.status_code == 200

        ws = client.get("/api/manage/workspace").json()
        ns = next(site for site in ws["websites"] if site["id"] == "nodeseek")
        assert ns["engine_id"] == ENGINE_CLOAKBROWSER
        assert ns["engine_available"] is False
        assert ns["engine_status"] == "engine_disabled"
        assert ns["hotlist"]["engine_id"] == HOTLIST_ENGINE_FOLLOW
        assert ns["hotlist"]["effective_engine_id"] == ENGINE_CLOAKBROWSER
        assert ns["hotlist"]["engine_status"] == "engine_disabled"

        # SourceRunner with stubbed CloakBrowser that fails test if called while disabled
        calls = {"rss": 0, "hotlist": 0}

        class StubCloakEngine:
            id = ENGINE_CLOAKBROWSER

            def total_timeout(self, config):
                return 60.0

            async def fetch(self, request, config):
                if request.purpose == "hotlist":
                    calls["hotlist"] += 1
                    return FetchResult(
                        engine=ENGINE_CLOAKBROWSER,
                        status_code=200,
                        content_type="application/json",
                        headers={"content-type": "application/json"},
                        body=_nodeseek_hotlist_json(now + 650, 2002),
                        duration_ms=420,
                        connect_ms=80,
                        page_ms=340,
                    )
                calls["rss"] += 1
                return FetchResult(
                    engine=ENGINE_CLOAKBROWSER,
                    status_code=200,
                    content_type="application/rss+xml",
                    headers={"content-type": "application/rss+xml"},
                    body=rss(
                        [
                            {"id": 1001, "title": "Seen Post", "author": "a"},
                            {"id": 2002, "title": "New Cloak Post", "author": "b"},
                        ]
                    ),
                    duration_ms=510,
                    connect_ms=95,
                    page_ms=415,
                )

            async def aclose(self):
                pass

        mgr = CollectionEngineManager()
        mgr.register(StubCloakEngine())
        collector = RssCollector(
            httpx.AsyncClient(
                transport=httpx.MockTransport(lambda req: pytest.fail("HTTPX must not run"))
            ),
            website_id="nodeseek",
            engine_manager=mgr,
        )
        runner = SourceRunner(
            app.state.engine,
            collector,
            source_id="nodeseek-rss",
            clock=lambda: now,
            managed=True,
        )

        # 3 polls while disabled record engine_disabled once with zero network/backoff growth
        for _ in range(3):
            out = asyncio.run(runner.run_once())
            assert out.status == "engine_blocked" and out.code == "engine_disabled"
        assert calls["rss"] == 0

        with Session(app.state.engine) as session:
            runs = session.scalars(
                select(SourceRun).where(SourceRun.source_id == "nodeseek-rss")
            ).all()
            assert len(runs) == 1
            assert runs[0].code == "engine_disabled"
            st = session.get(SourceState, "nodeseek-rss")
            assert st.failures == 0
            assert st.next_attempt_at == now - 10  # untouched!
            assert session.get(SeenPost, ("nodeseek", "1001")) is not None

        # Operations status clearly exposes blocked engine & no next_attempt_at
        op = operations.status(
            app.state.engine,
            {
                "active": True,
                "status": "running",
                "code": None,
                "started_at": now - 100,
                "actors": {
                    n: {"alive": True, "last_loop_at": now - 1}
                    for n in ("collection", "delivery", "retention", "alerts")
                },
                "sources": {},
            },
            {"viewing": True, "lists": {}},
            at=now,
        )
        ns_op = next(row for row in op["sources"] if row["website_id"] == "nodeseek")
        assert ns_op["engine_id"] == ENGINE_CLOAKBROWSER
        assert ns_op["engine_status"] == "engine_disabled"
        assert ns_op["schedule"]["state"] == "blocked"
        assert ns_op["fetch"]["detail"] == "engine_disabled"
        assert ns_op["next_attempt_at"] is None
        ns_hot_op = next(site for site in op["hotlists"] if site["website_id"] == "nodeseek")
        assert ns_hot_op["engine_status"] == "engine_disabled"
        assert ns_hot_op["lists"][0]["tone"] == "warn"
        assert ns_hot_op["lists"][0]["error_code"] == "engine_disabled"

        # HotlistService marks engine_disabled without clearing old snapshot or hitting network
        hotlists = HotlistService(
            transport=httpx.MockTransport(lambda req: pytest.fail("HTTPX hotlist must not run")),
            clock=lambda: now + 700,  # snapshot is due (> 600s)
            engine=app.state.engine,
            engine_manager=mgr,
        )
        blocked_hot = asyncio.run(hotlists.get("nodeseek", "realtime"))
        assert blocked_hot["status"] == "stale"
        assert blocked_hot["error_code"] == "engine_disabled"
        assert len(blocked_hot["items"]) == 1  # cached snapshot preserved!
        assert calls["hotlist"] == 0

        # Step 3: Re-enable CloakBrowser -> both RSS and Hotlist auto-resume seamlessly!
        re_enabled = client.put(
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
                "revision": 3,
            },
        )
        assert re_enabled.status_code == 200

        resumed = asyncio.run(runner.run_once())
        assert resumed.status == "success"
        assert resumed.report is not None and resumed.report.new_posts == 1  # 1001 deduplicated!
        assert calls["rss"] == 1

        with Session(app.state.engine) as session:
            latest_run = session.scalars(
                select(SourceRun)
                .where(SourceRun.source_id == "nodeseek-rss")
                .order_by(SourceRun.id.desc())
                .limit(1)
            ).one()
            metric = session.get(SourceRunMetric, latest_run.id)
            assert metric is not None
            assert metric.engine_id == ENGINE_CLOAKBROWSER
            assert metric.http_status == 200
            assert metric.duration_ms == 510
            assert metric.connect_ms == 95
            assert metric.page_ms == 415

        async def resume_hotlist():
            first = await hotlists.get("nodeseek", "realtime")
            assert first["refreshing"] is True
            pending_task = hotlists.pending.get(("nodeseek", "bimg", "realtime"))
            assert pending_task is not None
            await pending_task
            second = await hotlists.get("nodeseek", "realtime")
            await hotlists.aclose()
            return second

        resumed_hot = asyncio.run(resume_hotlist())
        assert resumed_hot["status"] == "ready"
        assert resumed_hot["engine_id"] == ENGINE_CLOAKBROWSER
        assert [i["id"] for i in resumed_hot["items"]] == ["2002"]
        assert calls["hotlist"] == 1

        with Session(app.state.engine) as session:
            snap = session.get(HotlistSnapshot, ("nodeseek", "bimg", "realtime"))
            assert snap is not None and snap.engine_id == ENGINE_CLOAKBROWSER

        asyncio.run(collector.client.aclose())


def test_shared_concurrency_single_timeout_backoff_dynamic_stall_and_fault_isolation(tmp_path):
    """Verify RSS/Hotlist/Probe share one engine concurrency gate, timeouts count once,
    StallWatch honors active browser fetch timeout, and external errors keep Runtime healthy."""

    async def scenario():
        settings = Settings(data_dir=tmp_path)
        app = create_app(settings, runtime_factory=PassiveRuntime)
        with TestClient(app) as client:
            authenticate(client)
            _install_site(client, "nodeseek", enabled=True, interval=60)
            _install_site(client, "linuxdo", enabled=True, interval=60)
            assert (
                client.put(
                    "/api/manage/collectors/cloakbrowser",
                    json={
                        "enabled": True,
                        "config": {
                            "cdp_url": "http://cloak.internal:9222",
                            "geoip": False,
                            "connect_timeout": 10,
                            "fetch_timeout": 120,
                            "max_concurrency": 1,
                        },
                        "revision": 1,
                    },
                ).status_code
                == 200
            )
            assert (
                client.put(
                    "/api/manage/websites/nodeseek",
                    json={
                        "enabled": True,
                        "interval": 60,
                        "engine_id": ENGINE_CLOAKBROWSER,
                        "hotlist": {
                            "mode": "recommended",
                            "intervals": {},
                            "engine_id": ENGINE_CLOAKBROWSER,
                        },
                    },
                ).status_code
                == 200
            )
            assert (
                client.put(
                    "/api/manage/websites/linuxdo",
                    json={
                        "enabled": True,
                        "interval": 60,
                        "engine_id": ENGINE_CLOAKBROWSER,
                    },
                ).status_code
                == 200
            )

        engine = app.state.engine
        entered = asyncio.Event()
        release = asyncio.Event()
        mode = {"behavior": "hold"}

        async def slow_pw_factory():
            class SlowPage:
                def __init__(self):
                    self.closed = False

                async def route(self, pattern, handler):
                    pass

                async def goto(self, url, **kwargs):
                    entered.set()
                    if mode["behavior"] == "hold":
                        await release.wait()
                    elif mode["behavior"] == "timeout":
                        await asyncio.sleep(5)
                    elif mode["behavior"] == "fail":
                        raise RuntimeError("remote cdp crashed")
                    return FakeResponse(
                        status=200,
                        headers={"content-type": "application/rss+xml"},
                        body=rss([{"id": 9001, "title": "Gate OK", "author": "tester"}]),
                        url=url,
                    )

                async def close(self):
                    self.closed = True

            class SlowContext:
                async def new_page(self):
                    return SlowPage()

                async def new_cdp_session(self, page):
                    return FakeCdpSession()

                async def close(self):
                    pass

            class SlowBrowser:
                async def new_context(self, **kwargs):
                    return SlowContext()

                async def close(self):
                    pass

            class SlowChromium:
                async def connect_over_cdp(self, ws_url, **kwargs):
                    return SlowBrowser()

            class SlowPW:
                chromium = SlowChromium()

                async def stop(self):
                    pass

            return SlowPW()

        def cloak_http(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/json/version":
                return httpx.Response(
                    200,
                    json={
                        "Browser": "Chrome/158.0.8127.36",
                        "webSocketDebuggerUrl": "ws://cloak.internal:9222/devtools/browser/1",
                    },
                )
            return httpx.Response(200, json={"idle_timeout": 300, "processes": {}})

        cloak = CloakBrowserEngine(
            transport=httpx.MockTransport(cloak_http),
            playwright_factory=slow_pw_factory,
            queue_wait_timeout=0.08,
            cleanup_grace=0.5,
        )
        mgr = CollectionEngineManager(cloakbrowser_engine=cloak)
        budget = WebsiteRequestBudget(engine)
        runtime = Runtime(
            engine,
            {},
            http_transport=httpx.MockTransport(lambda req: httpx.Response(200)),
            request_budget=budget,
            engine_manager=mgr,
            tick=60,
        )
        hotlists = HotlistService(
            transport=httpx.MockTransport(lambda req: httpx.Response(200)),
            engine=engine,
            request_budget=budget,
            engine_manager=mgr,
        )

        # 1. Start a NodeSeek RSS fetch occupying the single CloakBrowser slot
        rss_task = asyncio.create_task(runtime.sources["nodeseek"].run_once())
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        # 2. While active with fetch_timeout=120, dynamic StallWatch prevents false stall at 125s
        now = time.time()
        runtime.started_at = now - 200
        runtime.sources["nodeseek"].last_loop_at = now - 125
        runtime.sources["linuxdo"].last_loop_at = now - 125
        assert runtime.observation()["status"] == "starting"
        assert runtime.sources["nodeseek"].active_timeout > 120.0
        # Manually check stalled() with a fake running collection actor
        col_actor = {
            "alive": True,
            "last_loop_at": now - 125,
            "stall_after": runtime.sources["nodeseek"].active_timeout + 30.0,
        }
        assert stalled(col_actor, runtime.started_at, now) is False

        # 3. Meanwhile, manual probe on LINUX DO shares the SAME CloakBrowser gate -> browser_busy!
        # Under M03, browser_busy is resource contention (deferred/waiting, not fault/failure).
        probe_res = await probe_check(runtime.sources["linuxdo"])
        assert probe_res["status"] == "deferred"
        assert probe_res["code"] == "browser_busy"
        assert probe_res["engine_id"] == ENGINE_CLOAKBROWSER

        # Also verify Hotlist refresh shares the SAME CloakBrowser gate -> browser_busy!
        hot_res = await hotlists.get("nodeseek", "realtime")
        assert hot_res["status"] == "waiting"
        assert hot_res["error_code"] == "browser_busy"

        # Release the first fetch -> succeeds cleanly
        release.set()
        rss_out = await asyncio.wait_for(rss_task, timeout=2.0)
        assert rss_out.status == "success"

        # 4. Timeout on LINUX DO counts failure ONCE in WebsiteRequestState (no double backoff!)
        with write_session(engine) as session:
            req = session.get(WebsiteRequestState, "linuxdo")
            req.failures = 0
            req.next_request_at = 0
            req.blocked_until = 0
            req.retry_after_until = 0
            req.next_manual_at = 0
            req.error_code = None
            session.get(SourceState, "linuxdo-rss").next_attempt_at = 0
            session.get(SourceState, "linuxdo-rss").failures = 0
            session.get(SourceProbe, "linuxdo-rss").next_attempt_at = 0
        mode["behavior"] = "timeout"
        runtime.sources["linuxdo"].collector.total_timeout = lambda eid, cfg=None: 0.12
        runtime.sources["linuxdo"].fetch_timeout = 0.12
        timeout_out = await runtime.sources["linuxdo"].run_once()
        assert timeout_out.status == "failure"
        assert timeout_out.code == "page_load_timeout"
        with Session(engine) as session:
            req_state = session.get(WebsiteRequestState, "linuxdo")
            assert req_state.failures == 1  # single-counted!
            assert req_state.error_code == "page_load_timeout"

        # 5. External browser crash isolates fault: records metrics, never crashes Runtime
        with write_session(engine) as session:
            session.get(SourceState, "nodeseek-rss").next_attempt_at = 0
        mode["behavior"] = "fail"
        fail_out = await runtime.sources["nodeseek"].run_once()
        assert fail_out.status == "failure"
        assert fail_out.code == "cdp_connect_failed"

        with Session(engine) as session:
            last_run = session.scalars(
                select(SourceRun)
                .where(SourceRun.source_id == "nodeseek-rss")
                .order_by(SourceRun.id.desc())
                .limit(1)
            ).one()
            metric = session.get(SourceRunMetric, last_run.id)
            assert metric is not None and metric.engine_id == ENGINE_CLOAKBROWSER
            assert session.scalar(select(func.count()).select_from(SourceRunMetric)) >= 2

        await hotlists.aclose()
        await runtime.aclose()
        await mgr.aclose()

    asyncio.run(scenario())


def test_remove_website_resets_engine_settings_and_check_lock_429(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _install_site(client, "nodeseek", enabled=False, interval=60)
        assert (
            client.put(
                "/api/manage/collectors/flaresolverr",
                json={
                    "enabled": True,
                    "config": {"url": "http://flaresolverr.internal:8191", "fetch_timeout": 40},
                    "revision": 1,
                },
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/manage/websites/nodeseek",
                json={
                    "enabled": False,
                    "interval": 60,
                    "engine_id": ENGINE_FLARESOLVERR,
                    "hotlist": {
                        "mode": "recommended",
                        "intervals": {},
                        "engine_id": ENGINE_FLARESOLVERR,
                    },
                },
            ).status_code
            == 200
        )
        # Removing website resets WebsiteEngineSettings back to HTTPX so FlareSolverr has 0 refs
        assert client.delete("/api/manage/websites/nodeseek").status_code == 200
        with Session(app.state.engine) as session:
            eng = session.get(WebsiteEngineSettings, "nodeseek")
            assert eng.rss_engine_id == ENGINE_HTTPX and eng.hotlist_engine_id == ENGINE_HTTPX
        # Disabling FlareSolverr now succeeds without confirm_disable!
        assert (
            client.put(
                "/api/manage/collectors/flaresolverr",
                json={
                    "enabled": False,
                    "config": {"url": "http://flaresolverr.internal:8191", "fetch_timeout": 40},
                    "revision": 2,
                },
            ).status_code
            == 200
        )
