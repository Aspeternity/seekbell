"""Minimal reproduction & regression tests for PR #45 review items (H01-H05, M01-M06)."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from seekbell.collectors.base import (
    ENGINE_CLOAKBROWSER,
    ENGINE_HTTPX,
    EngineCheckResult,
    FetchRequest,
)
from seekbell.collectors.cloakbrowser_engine import CloakBrowserEngine
from seekbell.collectors.manager import CollectionEngineManager
from seekbell.config import Settings
from seekbell.db.models import (
    HotlistSnapshot,
    SourceRun,
    SourceState,
    SystemState,
    WebsiteEngineSettings,
)
from seekbell.db.transactions import write_session
from seekbell.domain.errors import SourceFailure
from seekbell.main import create_app
from seekbell.services import operations
from seekbell.services.hotlists import HotlistService
from seekbell.services.request_budget import WebsiteRequestBudget
from seekbell.services.runtime import Runtime
from seekbell.services.source_probe import check as probe_check
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tests.linuxdo_helpers import linuxdo_rss
from tests.rss_samples import Chunks, rss
from tests.runtime_helpers import PassiveRuntime
from tests.test_external_engines import FakeCdpSession, FakeResponse
from tests.test_management import authenticate


def _cloak_http_ok(
    *,
    root_sequence: list[dict] | None = None,
    version_delay: float = 0.0,
):
    seq = list(root_sequence or [{"idle_timeout": 300, "processes": {}}])

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            payload = seq.pop(0) if len(seq) > 1 else seq[0]
            return httpx.Response(200, json=payload)
        if request.url.path == "/json/version":
            if version_delay > 0:
                await asyncio.sleep(version_delay)
            return httpx.Response(
                200,
                json={
                    "Browser": "Chrome/158.0.8127.36",
                    "webSocketDebuggerUrl": "ws://cloak.example.test:9222/devtools/browser/1",
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _setup_site(client: TestClient, site: str, *, enabled: bool = True, interval: int = 60):
    assert client.post("/api/manage/websites", json={"adapter_id": site}).status_code == 201
    assert (
        client.put(
            f"/api/manage/websites/{site}", json={"enabled": enabled, "interval": interval}
        ).status_code
        == 200
    )


def _enable_cloak(
    client: TestClient, *, revision: int = 1, cdp_url: str = "http://cloak.example.test:9222"
):
    res = client.put(
        "/api/manage/collectors/cloakbrowser",
        json={
            "enabled": True,
            "config": {
                "cdp_url": cdp_url,
                "geoip": False,
                "connect_timeout": 10,
                "fetch_timeout": 60,
                "max_concurrency": 1,
            },
            "revision": revision,
        },
    )
    assert res.status_code == 200
    return res.json()["engine"]


# ---------------------------------------------------------------------------
# H01: CloakBrowser unexpected communication errors isolated in REAL Runtime
# ---------------------------------------------------------------------------


def test_h01_cloakbrowser_unexpected_errors_isolated_in_real_runtime(tmp_path):
    """Real Runtime stays healthy when CloakBrowser fails across every browser phase."""
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _setup_site(client, "nodeseek", enabled=True, interval=10)
        _enable_cloak(client)
        assert (
            client.put(
                "/api/manage/websites/nodeseek",
                json={"enabled": True, "interval": 10, "engine_id": ENGINE_CLOAKBROWSER},
            ).status_code
            == 200
        )

    phases = [
        "pw_start",
        "new_context",
        "new_page",
        "route",
        "cdp_session",
        "cdp_send",
        "all_headers",
        "body",
    ]
    current = {"phase": "pw_start"}

    async def failing_pw_factory():
        if current["phase"] == "pw_start":
            raise OSError("playwright driver pipe broken")

        class BadResponse:
            status = 200
            url = "https://rss.nodeseek.com/"
            headers = {"content-type": "application/rss+xml"}

            async def all_headers(self):
                if current["phase"] == "all_headers":
                    raise RuntimeError("Protocol error (Network.getResponseHeaders): Target closed")
                return dict(self.headers)

            async def body(self):
                if current["phase"] == "body":
                    raise RuntimeError("Target page, context or browser has been closed")
                return rss([{"id": 1, "title": "OK", "author": "a"}])

        class BadCdp(FakeCdpSession):
            async def send(self, method, params=None):
                if current["phase"] == "cdp_send":
                    raise RuntimeError("CDP session closed unexpectedly")
                return {}

        class BadPage:
            async def route(self, pattern, handler):
                if current["phase"] == "route":
                    raise RuntimeError("Page route registration failed: browser crashed")

            async def goto(self, url, **kwargs):
                return BadResponse()

            async def close(self):
                pass

        class BadContext:
            def on(self, event, handler):
                pass

            async def route(self, pattern, handler):
                if current["phase"] == "route":
                    raise RuntimeError("Context route failed: browser crashed")

            async def new_page(self):
                if current["phase"] == "new_page":
                    raise ConnectionResetError("websocket reset")
                return BadPage()

            async def new_cdp_session(self, page):
                if current["phase"] == "cdp_session":
                    raise RuntimeError("Session closed")
                return BadCdp()

            async def close(self):
                pass

        class BadBrowser:
            async def new_context(self, **kwargs):
                if current["phase"] == "new_context":
                    raise RuntimeError("Browser disconnected")
                return BadContext()

            async def close(self):
                pass

        class BadPW:
            chromium = type(
                "C",
                (),
                {
                    "connect_over_cdp": staticmethod(
                        lambda *a, **kw: asyncio.sleep(0, result=BadBrowser())
                    )
                },
            )()

            async def stop(self):
                pass

        return BadPW()

    async def scenario():
        cloak = CloakBrowserEngine(
            transport=_cloak_http_ok(),
            playwright_factory=failing_pw_factory,
        )
        mgr = CollectionEngineManager(cloakbrowser_engine=cloak)
        runtime = Runtime(
            app.state.engine,
            {},
            http_transport=httpx.MockTransport(lambda req: httpx.Response(200)),
            engine_manager=mgr,
            tick=0.05,
        )
        await runtime.start()
        try:
            assert runtime.healthy and runtime.active
            for idx, phase in enumerate(phases):
                current["phase"] = phase
                # Reset playwright cached handle only when testing startup failure
                if phase == "pw_start":
                    cloak._playwright = None
                with write_session(app.state.engine) as session:
                    st = session.get(SourceState, "nodeseek-rss")
                    st.next_attempt_at = 0
                # Wait until the real background collection actor writes a new failure SourceRun
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    with Session(app.state.engine) as session:
                        count = session.scalar(
                            select(func.count())
                            .select_from(SourceRun)
                            .where(SourceRun.source_id == "nodeseek-rss")
                        )
                    if count >= idx + 1:
                        break
                    await asyncio.sleep(0.03)
                assert runtime.healthy and runtime.active, f"Runtime crashed at phase={phase}"
                assert runtime.status == "running"
                assert count >= idx + 1, f"Collection actor stopped progressing at phase={phase}"
        finally:
            await runtime.aclose()
            await mgr.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H02: Disabled LINUX DO RSS engine must NOT block independent available hotlist
# ---------------------------------------------------------------------------


def test_h02_disabled_linuxdo_rss_engine_does_not_block_independent_hotlist(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _setup_site(client, "linuxdo", enabled=True, interval=60)
        _enable_cloak(client)
        # LINUX DO RSS -> CloakBrowser, Hotlist -> HTTPX (independent!)
        assert (
            client.put(
                "/api/manage/websites/linuxdo",
                json={
                    "enabled": True,
                    "interval": 60,
                    "engine_id": ENGINE_CLOAKBROWSER,
                    "hotlist": {"mode": "recommended", "intervals": {}, "engine_id": ENGINE_HTTPX},
                },
            ).status_code
            == 200
        )
        # Disable CloakBrowser with confirmation; RSS is now blocked with next_attempt_at <= now
        assert (
            client.put(
                "/api/manage/collectors/cloakbrowser",
                json={
                    "enabled": False,
                    "config": {
                        "cdp_url": "http://cloak.example.test:9222",
                        "geoip": False,
                        "connect_timeout": 10,
                        "fetch_timeout": 60,
                        "max_concurrency": 1,
                    },
                    "revision": 2,
                    "confirm_disable": True,
                },
            ).status_code
            == 200
        )

    now = 3_000_000.0
    with write_session(app.state.engine) as session:
        session.get(SourceState, "linuxdo-rss").next_attempt_at = now - 30

    async def scenario():
        hotlists = HotlistService(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml; charset=utf-8"},
                    stream=Chunks(linuxdo_rss(9101)),
                )
            ),
            clock=lambda: now,
            engine=app.state.engine,
            collection_active=lambda: True,
        )
        try:
            result = await hotlists.get("linuxdo", "hot")
            assert result["status"] == "ready", f"Unexpected hotlist result: {result}"
            assert result["error_code"] is None
            assert [item["id"] for item in result["items"]] == ["9101"]
        finally:
            await hotlists.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H03: Cancellation cleans up goto_task / oversize_task and never races slot release
# ---------------------------------------------------------------------------


def test_h03_cancel_during_goto_and_cleanup_leaves_no_dangling_tasks_or_slot_leak():
    goto_started = asyncio.Event()
    goto_cancelled = asyncio.Event()
    cleanup_entered = asyncio.Event()
    cleanup_finished = asyncio.Event()
    slot_active_during_cleanup = []

    async def scenario():
        async def pw_factory():
            class HangingPage:
                async def route(self, pattern, handler):
                    pass

                async def goto(self, url, **kwargs):
                    goto_started.set()
                    try:
                        await asyncio.sleep(30)
                    except asyncio.CancelledError:
                        goto_cancelled.set()
                        raise

                async def close(self):
                    cleanup_entered.set()
                    await asyncio.sleep(0.08)
                    slot_active_during_cleanup.append(engine._active)
                    cleanup_finished.set()

            class HangingContext:
                def on(self, event, handler):
                    pass

                async def route(self, pattern, handler):
                    pass

                async def new_page(self):
                    return HangingPage()

                async def new_cdp_session(self, page):
                    return FakeCdpSession()

                async def close(self):
                    pass

            class HangingBrowser:
                async def new_context(self, **kwargs):
                    return HangingContext()

                async def close(self):
                    pass

            class HangingPW:
                chromium = type(
                    "C",
                    (),
                    {
                        "connect_over_cdp": staticmethod(
                            lambda *a, **kw: asyncio.sleep(0, result=HangingBrowser())
                        )
                    },
                )()

                async def stop(self):
                    pass

            return HangingPW()

        engine = CloakBrowserEngine(
            transport=_cloak_http_ok(),
            playwright_factory=pw_factory,
            cleanup_grace=1.0,
        )
        req = FetchRequest(
            url="https://rss.nodeseek.com/",
            expected_format="rss",
            website_id="nodeseek",
            accept="application/rss+xml",
        )
        cfg = {
            "cdp_url": "http://cloak.example.test:9222",
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 60,
            "max_concurrency": 1,
        }
        task = asyncio.create_task(engine.fetch(req, cfg))
        await asyncio.wait_for(goto_started.wait(), timeout=2.0)

        # First cancel while inside goto()
        task.cancel()
        await asyncio.wait_for(cleanup_entered.wait(), timeout=2.0)
        # Second cancel while inside cleanup()!
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)

        # goto_task was cancelled, cleanup completed BEFORE slot release, and slot is now 0
        assert goto_cancelled.is_set(), "goto_task was not cancelled on outer task cancellation"
        assert cleanup_finished.is_set(), "cleanup did not finish before fetch() returned"
        assert slot_active_during_cleanup == [1], "slot was released before cleanup finished"
        assert engine._active == 0, "concurrency slot leaked after double cancellation"
        await engine.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H04: Browser network security boundary (hosts, subresources, popups, redirects)
# ---------------------------------------------------------------------------


def test_h04_browser_network_security_hosts_subresources_popups_and_redirects():
    engine = CloakBrowserEngine(transport=_cloak_http_ok())
    target = "https://rss.nodeseek.com/"

    # Block private, loopback, CGNAT, metadata, Docker single-label, and obfuscated numeric IPs
    for bad in (
        "https://cloakbrowser/json/version",
        "https://flaresolverr/v1",
        "https://100.64.0.1/internal",
        "https://[::ffff:127.0.0.1]/admin",
        "https://169.254.169.254/latest/meta-data/",
        "https://0x7f000001/secret",
        "https://2130706433/secret",
        "https://0177.0.0.1/secret",
        "http://rss.nodeseek.com/",
        "file:///etc/passwd",
    ):
        assert not engine._route_allowed(target, bad, is_nav=False, res_type="script"), bad
        assert not engine._route_allowed(target, bad, is_nav=True, res_type="document"), bad

    # Non-HTTP(S) schemes and credentialed URLs remain blocked, while public HTTPS subresources
    # (CDNs, images, fonts, scripts) are allowed under normal browser lifecycle.
    assert not engine._route_allowed(
        target, "wss://rss.nodeseek.com/ws", is_nav=False, res_type="websocket"
    )
    assert not engine._route_allowed(
        target, "https://user:pass@cdn.example.test/x.js", is_nav=False, res_type="script"
    )
    assert not engine._route_allowed(
        target,
        "https://evil.example.com/landing",
        is_nav=True,
        res_type="document",
        is_main_frame=True,
    )
    assert engine._route_allowed(
        target, "https://cdn.example.com/x.js", is_nav=False, res_type="script"
    )
    assert engine._route_allowed(
        target, "https://cdn.example.com/logo.png", is_nav=False, res_type="image"
    )

    # Same-site and Cloudflare challenge scripts allowed
    assert engine._route_allowed(
        target, "https://rss.nodeseek.com/cdn-cgi/challenge.js", is_nav=False, res_type="script"
    )
    assert engine._route_allowed(
        target,
        "https://challenges.cloudflare.com/turnstile/v0/api.js",
        is_nav=False,
        res_type="script",
    )

    # Popup auto-close + context-level route + CDP redirect interception
    async def scenario():
        context_routed = []
        popup_closed = asyncio.Event()

        class FakePopup:
            async def close(self):
                popup_closed.set()

        class RedirectingPage:
            def __init__(self, cdp, ctx):
                self._cdp = cdp
                self._ctx = ctx

            async def route(self, pattern, handler):
                pass

            async def goto(self, url, **kwargs):
                # Trigger a popup and an unsafe cross-origin redirect via CDP event
                for cb in self._ctx.page_handlers:
                    cb(FakePopup())
                self._cdp.emit(
                    "Network.requestWillBeSent",
                    {
                        "type": "Document",
                        "requestId": "req-1",
                        "redirectResponse": {"status": 302},
                        "request": {"url": "http://127.0.0.1:8000/internal"},
                    },
                )
                return FakeResponse(
                    url="https://rss.nodeseek.com/",
                    status=200,
                    headers={"content-type": "application/rss+xml"},
                    body=rss([{"id": 1, "title": "x", "author": "a"}]),
                )

            async def close(self):
                pass

        class InspectContext:
            def __init__(self):
                self.page_handlers = []
                self.cdp = FakeCdpSession()

            def on(self, event, handler):
                if event == "page":
                    self.page_handlers.append(handler)

            async def route(self, pattern, handler):
                context_routed.append(pattern)

            async def new_page(self):
                return RedirectingPage(self.cdp, self)

            async def new_cdp_session(self, page):
                return self.cdp

            async def close(self):
                pass

        class InspectBrowser:
            async def new_context(self, **kwargs):
                return InspectContext()

            async def close(self):
                pass

        async def pw_factory():
            return type(
                "PW",
                (),
                {
                    "chromium": type(
                        "C",
                        (),
                        {
                            "connect_over_cdp": staticmethod(
                                lambda *a, **kw: asyncio.sleep(0, result=InspectBrowser())
                            )
                        },
                    )(),
                    "stop": staticmethod(lambda: asyncio.sleep(0)),
                },
            )()

        eng = CloakBrowserEngine(transport=_cloak_http_ok(), playwright_factory=pw_factory)
        with pytest.raises(SourceFailure) as exc:
            await eng.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                {
                    "cdp_url": "http://cloak.example.test:9222",
                    "geoip": False,
                    "connect_timeout": 10,
                    "fetch_timeout": 60,
                    "max_concurrency": 1,
                },
            )
        assert exc.value.code == "http_302"
        assert context_routed == ["**/*"]
        await asyncio.wait_for(popup_closed.wait(), timeout=1.0)
        await eng.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H05: Disabling and re-enabling hotlist engine preserves existing access backoff
# ---------------------------------------------------------------------------


def test_h05_disable_and_reenable_hotlist_preserves_access_backoff(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _setup_site(client, "nodeseek", enabled=True, interval=60)
        _enable_cloak(client)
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
                        "engine_id": ENGINE_CLOAKBROWSER,
                    },
                },
            ).status_code
            == 200
        )

        now = [4_000_000.0]
        fetch_calls = {"count": 0}

        class FailingThenOkCloak:
            id = ENGINE_CLOAKBROWSER

            def total_timeout(self, config):
                return 60.0

            async def fetch(self, request, config):
                fetch_calls["count"] += 1
                if fetch_calls["count"] == 1:
                    raise SourceFailure("http_429", retry_after=300, engine=ENGINE_CLOAKBROWSER)
                return type(
                    "R",
                    (),
                    {
                        "engine": ENGINE_CLOAKBROWSER,
                        "status_code": 200,
                        "duration_ms": 100,
                        "connect_ms": 20,
                        "page_ms": 80,
                        "body": json.dumps(
                            {
                                "updated_at": now[0],
                                "posts": [{"post": {"id": 55, "title": "After Backoff"}}],
                            }
                        ).encode(),
                    },
                )()

            async def aclose(self):
                pass

        mgr = CollectionEngineManager()
        mgr.register(FailingThenOkCloak())
        hotlists = HotlistService(
            clock=lambda: now[0],
            engine=app.state.engine,
            engine_manager=mgr,
        )

        async def step_get():
            return await hotlists.get("nodeseek", "realtime")

        # 1. Fail once with 429 Retry-After=300s -> backoff until now + 300
        first = asyncio.run(step_get())
        assert first["error_code"] == "http_429"
        assert first["next_attempt_at"] >= now[0] + 300
        assert fetch_calls["count"] == 1

        # 2. Disable CloakBrowser -> reports engine_disabled without erasing backoff!
        assert (
            client.put(
                "/api/manage/collectors/cloakbrowser",
                json={
                    "enabled": False,
                    "config": {
                        "cdp_url": "http://cloak.example.test:9222",
                        "geoip": False,
                        "connect_timeout": 10,
                        "fetch_timeout": 60,
                        "max_concurrency": 1,
                    },
                    "revision": 2,
                    "confirm_disable": True,
                },
            ).status_code
            == 200
        )
        disabled_view = asyncio.run(step_get())
        assert disabled_view["error_code"] == "engine_disabled"

        # 3. Re-enable CloakBrowser only 10s later (still inside 300s access backoff!)
        now[0] += 10.0
        _enable_cloak(client, revision=3)
        still_backed_off = asyncio.run(step_get())
        assert fetch_calls["count"] == 1, "Access backoff was wiped across disable/re-enable!"
        assert still_backed_off["next_attempt_at"] >= now[0] + 280

        # 4. Once 300s elapses, hotlist resumes cleanly
        now[0] += 300.0
        resumed = asyncio.run(step_get())
        assert fetch_calls["count"] == 2
        assert resumed["status"] == "ready"
        asyncio.run(hotlists.aclose())


# ---------------------------------------------------------------------------
# M01: Engine connection test re-validates revision before persisting
# ---------------------------------------------------------------------------


def test_m01_engine_test_does_not_overwrite_newer_revision(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _enable_cloak(client, revision=1, cdp_url="http://old.example.test:9222")

        in_check = threading.Event()
        release_check = threading.Event()

        async def slow_check(config):
            in_check.set()
            await asyncio.to_thread(release_check.wait, 5.0)
            return EngineCheckResult(
                engine=ENGINE_CLOAKBROWSER,
                status="ok",
                checked_at=time.time(),
                duration_ms=50,
                browser_version="Chrome/OLD",
            )

        app.state.engine_manager.get(ENGINE_CLOAKBROWSER).check = slow_check

        result_holder = {}

        def run_test_req():
            result_holder["res"] = client.post("/api/manage/collectors/cloakbrowser/test", json={})

        t = threading.Thread(target=run_test_req)
        t.start()
        assert in_check.wait(timeout=3.0)

        # Concurrent config update increments revision 2 -> 3 while test is in flight
        updated = _enable_cloak(client, revision=2, cdp_url="http://new.example.test:9222")
        assert updated["revision"] == 3

        release_check.set()
        t.join(timeout=5.0)
        res = result_holder["res"]
        assert res.status_code == 200
        assert res.json()["persisted"] is False

        # DB must NOT have been overwritten by the stale check for old.example.test
        engines = {e["id"]: e for e in client.get("/api/manage/collectors").json()["engines"]}
        assert engines["cloakbrowser"]["last_check"] is None


# ---------------------------------------------------------------------------
# M02: GeoIP status does not falsely claim active from pre-existing static tz/locale
# ---------------------------------------------------------------------------


def test_m02_geoip_status_distinguishes_verified_from_preexisting_static_timezone():
    async def run_check(before_root, after_root, *, geoip: bool):
        async def pw_factory():
            return type(
                "PW",
                (),
                {
                    "chromium": type(
                        "C",
                        (),
                        {
                            "connect_over_cdp": staticmethod(
                                lambda *a, **kw: asyncio.sleep(
                                    0,
                                    result=type(
                                        "B", (), {"close": staticmethod(lambda: asyncio.sleep(0))}
                                    )(),
                                )
                            )
                        },
                    )(),
                    "stop": staticmethod(lambda: asyncio.sleep(0)),
                },
            )()

        eng = CloakBrowserEngine(
            transport=_cloak_http_ok(root_sequence=[before_root, after_root]),
            playwright_factory=pw_factory,
        )
        try:
            return await eng.check(
                {
                    "cdp_url": "http://cloak.example.test:9222",
                    "geoip": geoip,
                    "connect_timeout": 10,
                    "fetch_timeout": 60,
                    "max_concurrency": 1,
                }
            )
        finally:
            await eng.aclose()

    # Case 1: Pre-existing shared browser with static tz/locale (no geoip flag) -> unverified
    r1 = asyncio.run(
        run_check(
            {
                "idle_timeout": 300,
                "processes": {"__default__": {"timezone": "UTC", "locale": "en-US"}},
            },
            {
                "idle_timeout": 300,
                "processes": {"__default__": {"timezone": "UTC", "locale": "en-US"}},
            },
            geoip=True,
        )
    )
    assert r1.geoip_status == "unverified"
    assert r1.actual_timezone == "UTC"

    # Case 2: Fresh launch with explicit geoip=False even though static timezone exists -> mismatch!
    r2 = asyncio.run(
        run_check(
            {"idle_timeout": 300, "processes": {}},
            {
                "idle_timeout": 300,
                "processes": {
                    "__default__": {"geoip": False, "timezone": "UTC", "locale": "en-US"}
                },
            },
            geoip=True,
        )
    )
    assert r2.geoip_status == "mismatch"

    # Case 3: Fresh launch with geoip=True and both timezone & locale -> active!
    r3 = asyncio.run(
        run_check(
            {"idle_timeout": 300, "processes": {}},
            {
                "idle_timeout": 300,
                "processes": {"__default__": {"timezone": "Asia/Tokyo", "locale": "ja-JP"}},
            },
            geoip=True,
        )
    )
    assert r3.geoip_status == "active"

    # Case 4: geoip=False with static tz/locale (no explicit geoip flag) -> unverified
    r4 = asyncio.run(
        run_check(
            {"idle_timeout": 300, "processes": {"__default__": {"timezone": "UTC"}}},
            {"idle_timeout": 300, "processes": {"__default__": {"timezone": "UTC"}}},
            geoip=False,
        )
    )
    assert r4.geoip_status == "unverified"


# ---------------------------------------------------------------------------
# M03: browser_busy defers cleanly without failure count, failure SourceRun, or alerts
# ---------------------------------------------------------------------------


def test_m03_browser_busy_defers_without_failure_count_or_alert(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _setup_site(client, "nodeseek", enabled=True, interval=60)
        _enable_cloak(client)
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

    async def scenario():
        cloak = CloakBrowserEngine(transport=_cloak_http_ok(), queue_wait_timeout=0.03)
        # Occupy the single concurrency slot
        cloak._active = 1
        mgr = CollectionEngineManager(cloakbrowser_engine=cloak)
        budget = WebsiteRequestBudget(app.state.engine)
        runtime = Runtime(
            app.state.engine,
            {},
            http_transport=httpx.MockTransport(lambda req: httpx.Response(200)),
            request_budget=budget,
            engine_manager=mgr,
            tick=60,
        )
        hotlists = HotlistService(
            engine=app.state.engine,
            request_budget=budget,
            engine_manager=mgr,
        )
        try:
            # 1. SourceRunner defers without failure record or system fault alert
            out = await runtime.sources["nodeseek"].run_once()
            assert out.status == "backoff" and out.code == "browser_busy"
            with Session(app.state.engine) as session:
                st = session.get(SourceState, "nodeseek-rss")
                assert st.failures == 0
                assert session.scalar(select(func.count()).select_from(SourceRun)) == 0
                sys_state = session.get(SystemState, "source:nodeseek-rss")
                assert sys_state is None or not sys_state.fault

            # 2. Hotlist defers without incrementing failures
            hot = await hotlists.get("nodeseek", "realtime")
            assert hot["status"] == "waiting" and hot["error_code"] == "browser_busy"
            key = ("nodeseek", "bimg", "realtime")
            assert hotlists.states[key]["failures"] == 0

            # 3. Manual probe records deferred instead of failure
            probe = await probe_check(runtime.sources["nodeseek"])
            assert probe["status"] == "deferred"
            assert probe["code"] == "browser_busy"
            assert probe["engine_id"] == ENGINE_CLOAKBROWSER
        finally:
            cloak._active = 0
            await hotlists.aclose()
            await runtime.aclose()
            await mgr.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# M04: Connect phase strictly shares one single connect_timeout deadline
# ---------------------------------------------------------------------------


def test_m04_connect_phase_shares_single_connect_timeout():
    async def scenario():
        # Case A: /json/version (1.6s) + connect_over_cdp (2.5s) must share one 3s connect budget
        async def pw_slow_connect():
            class SlowChromium:
                async def connect_over_cdp(self, ws_url, *, timeout=10000):
                    await asyncio.sleep(2.5)
                    raise AssertionError("Should have timed out inside shared 3s connect deadline")

            return type(
                "PW",
                (),
                {"chromium": SlowChromium(), "stop": staticmethod(lambda: asyncio.sleep(0))},
            )()

        eng = CloakBrowserEngine(
            transport=_cloak_http_ok(version_delay=1.6),
            playwright_factory=pw_slow_connect,
        )
        t0 = time.monotonic()
        with pytest.raises(SourceFailure) as exc:
            await eng.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                {
                    "cdp_url": "http://cloak.example.test:9222",
                    "geoip": False,
                    "connect_timeout": 3,
                    "fetch_timeout": 20,
                    "max_concurrency": 1,
                },
            )
        elapsed = time.monotonic() - t0
        assert exc.value.code == "engine_unreachable"
        # Before fix: 1.6s + (3s + 1s) = 5.6s; after fix: strictly <= 3.5s
        assert elapsed < 3.6, f"Connect phase exceeded shared 3s connect_timeout: {elapsed:.2f}s"
        await eng.aclose()

        # Case B: /json/version (1.6s) + slow Playwright driver startup (2.5s) shares the same 3s
        async def pw_slow_driver():
            await asyncio.sleep(2.5)
            raise AssertionError("Driver startup should time out inside shared 3s connect deadline")

        eng2 = CloakBrowserEngine(
            transport=_cloak_http_ok(version_delay=1.6),
            playwright_factory=pw_slow_driver,
        )
        t1 = time.monotonic()
        with pytest.raises(SourceFailure) as exc2:
            await eng2.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                {
                    "cdp_url": "http://cloak.example.test:9222",
                    "geoip": False,
                    "connect_timeout": 3,
                    "fetch_timeout": 20,
                    "max_concurrency": 1,
                },
            )
        elapsed2 = time.monotonic() - t1
        assert exc2.value.code == "engine_unreachable"
        assert elapsed2 < 3.6, f"Driver startup exceeded shared 3s connect_timeout: {elapsed2:.2f}s"
        await eng2.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# M05: Diagnostics separate configured, last-attempted, and snapshot source engines
# ---------------------------------------------------------------------------


def test_m05_hotlist_diagnostics_separate_configured_attempted_and_snapshot_engines(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        _setup_site(client, "nodeseek", enabled=True, interval=60)
        _enable_cloak(client)

        now = 5_000_000.0
        with write_session(app.state.engine) as session:
            session.add(
                HotlistSnapshot(
                    website_id="nodeseek",
                    provider_id="bimg",
                    period="realtime",
                    fetched_at=now - 100,
                    source_updated_at=now - 100,
                    engine_id=ENGINE_HTTPX,
                    items=[{"id": "1", "rank": 1, "title": "Cached by HTTPX"}],
                )
            )
            session.get(WebsiteEngineSettings, "nodeseek").hotlist_engine_id = ENGINE_CLOAKBROWSER

        # Simulate memory state created by _prepare BEFORE any refresh attempt occurs
        hotlists = HotlistService(clock=lambda: now, engine=app.state.engine)
        asyncio.run(hotlists._prepare("nodeseek", "realtime"))
        obs = hotlists.observation()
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
            obs,
            at=now,
        )
        ns_hot = next(s for s in op["hotlists"] if s["website_id"] == "nodeseek")
        rt = next(item for item in ns_hot["lists"] if item["period"] == "realtime")
        assert rt["configured_engine_id"] == ENGINE_CLOAKBROWSER
        assert rt["last_engine_id"] is None
        assert rt["snapshot_engine_id"] == ENGINE_HTTPX
        asyncio.run(hotlists.aclose())


# ---------------------------------------------------------------------------
# M06: HotlistService.wake() from a sync worker thread is thread-safe
# ---------------------------------------------------------------------------


def test_m06_hotlist_wake_from_sync_worker_thread_is_thread_safe():
    async def scenario():
        hotlists = HotlistService()
        hotlists.bind_loop(asyncio.get_running_loop())
        hotlists.wait_seconds = 5

        woke = asyncio.Event()
        changed_before = hotlists.changed

        async def waiter():
            await changed_before.wait()
            woke.set()

        waiter_task = asyncio.create_task(waiter())
        await asyncio.sleep(0.02)

        errors = []

        def worker():
            try:
                hotlists.wake(nudge=True)
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=2.0)

        await asyncio.wait_for(woke.wait(), timeout=2.0)
        await waiter_task
        assert not errors
        assert hotlists.nudge.is_set()
        await hotlists.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H06: Primary page is never mistaken for a popup when context emits "page"
# ---------------------------------------------------------------------------


def test_h06_primary_page_not_closed_when_context_emits_page_event():
    async def scenario():
        popup_closed = asyncio.Event()
        primary_closed_during_goto = []

        class FakePopup:
            def __init__(self):
                self.closed = False

            async def close(self):
                self.closed = True
                popup_closed.set()

        class PrimaryPage:
            def __init__(self, cdp, ctx):
                self._cdp = cdp
                self._ctx = ctx
                self.closed = False
                self.popup_handlers = []

            def on(self, event, handler):
                if event == "popup":
                    self.popup_handlers.append(handler)

            async def goto(self, url, **kwargs):
                # Yield so any wrongly-scheduled popup close on the primary page would fire!
                await asyncio.sleep(0.02)
                primary_closed_during_goto.append(self.closed)
                assert not self.closed, "Primary collection page was mistakenly closed as a popup!"
                # Emit a real secondary popup via context "page" event -> must be closed.
                popup = FakePopup()
                for cb in self._ctx.page_handlers:
                    cb(popup)
                # Also re-emit the primary page itself -> ownership guard must still ignore it!
                for cb in self._ctx.page_handlers:
                    cb(self)
                await asyncio.sleep(0.02)
                assert not self.closed
                return FakeResponse(
                    url="https://rss.nodeseek.com/",
                    status=200,
                    headers={"content-type": "application/rss+xml"},
                    body=rss([{"id": 601, "title": "Primary Safe", "author": "alice"}]),
                )

            async def close(self):
                self.closed = True

        class PlaywrightLikeContext:
            def __init__(self):
                self.page_handlers = []
                self.pages = []
                self.cdp = FakeCdpSession()
                self.closed = False

            def on(self, event, handler):
                if event == "page":
                    self.page_handlers.append(handler)

            async def route(self, pattern, handler):
                pass

            async def new_page(self):
                page = PrimaryPage(self.cdp, self)
                self.pages.append(page)
                # Simulate real Playwright: context emits "page" for new_page() itself!
                for cb in list(self.page_handlers):
                    cb(page)
                return page

            async def new_cdp_session(self, page):
                return self.cdp

            async def close(self):
                self.closed = True

        ctx_holder = []

        class FakeBrowser:
            async def new_context(self, **kwargs):
                ctx = PlaywrightLikeContext()
                ctx_holder.append(ctx)
                return ctx

            async def close(self):
                pass

        async def pw_factory():
            return type(
                "PW",
                (),
                {
                    "chromium": type(
                        "C",
                        (),
                        {
                            "connect_over_cdp": staticmethod(
                                lambda *a, **kw: asyncio.sleep(0, result=FakeBrowser())
                            )
                        },
                    )(),
                    "stop": staticmethod(lambda: asyncio.sleep(0)),
                },
            )()

        eng = CloakBrowserEngine(transport=_cloak_http_ok(), playwright_factory=pw_factory)
        try:
            res = await eng.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                {
                    "cdp_url": "http://cloak.example.test:9222",
                    "geoip": False,
                    "connect_timeout": 10,
                    "fetch_timeout": 20,
                    "max_concurrency": 1,
                },
            )
            assert res.status_code == 200
            assert b"Primary Safe" in res.body
            assert primary_closed_during_goto == [False]
            assert popup_closed.is_set()
            assert ctx_holder[0].closed is True
            assert eng._active == 0
        finally:
            await eng.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H07: Cleanup cancellation semantics (first cancel, repeated cancels, timeout, failure)
# ---------------------------------------------------------------------------


def test_h07_cleanup_cancellation_timeout_failure_single_and_repeated_cancels():
    async def scenario():
        cfg = {
            "cdp_url": "http://cloak.example.test:9222",
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 20,
            "max_concurrency": 1,
        }
        req = FetchRequest(
            url="https://rss.nodeseek.com/",
            expected_format="rss",
            website_id="nodeseek",
            accept="application/rss+xml",
        )

        def build_engine(
            *,
            page_close_impl=None,
            context_close_impl=None,
            browser_close_impl=None,
            cdp_detach_impl=None,
            cleanup_grace=1.0,
        ):
            events = []

            class TrackedCdp(FakeCdpSession):
                async def detach(self):
                    events.append("cdp.detach:start")
                    if cdp_detach_impl:
                        await cdp_detach_impl()
                    self.detached = True
                    events.append("cdp.detach:done")

            class TrackedPage:
                def __init__(self, cdp):
                    self._cdp = cdp

                async def goto(self, url, **kwargs):
                    return FakeResponse(
                        url="https://rss.nodeseek.com/",
                        status=200,
                        headers={"content-type": "application/rss+xml"},
                        body=rss([{"id": 701, "title": "H07", "author": "bob"}]),
                    )

                async def close(self):
                    events.append("page.close:start")
                    if page_close_impl:
                        await page_close_impl()
                    events.append("page.close:done")

            class TrackedContext:
                def __init__(self):
                    self.cdp = TrackedCdp()

                async def route(self, pattern, handler):
                    pass

                async def new_page(self):
                    return TrackedPage(self.cdp)

                async def new_cdp_session(self, page):
                    return self.cdp

                async def close(self):
                    events.append("context.close:start")
                    if context_close_impl:
                        await context_close_impl()
                    events.append("context.close:done")

            class TrackedBrowser:
                async def new_context(self, **kwargs):
                    return TrackedContext()

                async def close(self):
                    events.append("browser.close:start")
                    if browser_close_impl:
                        await browser_close_impl()
                    events.append("browser.close:done")

            async def pw_factory():
                return type(
                    "PW",
                    (),
                    {
                        "chromium": type(
                            "C",
                            (),
                            {
                                "connect_over_cdp": staticmethod(
                                    lambda *a, **kw: asyncio.sleep(0, result=TrackedBrowser())
                                )
                            },
                        )(),
                        "stop": staticmethod(lambda: asyncio.sleep(0)),
                    },
                )()

            eng = CloakBrowserEngine(
                transport=_cloak_http_ok(),
                playwright_factory=pw_factory,
                cleanup_grace=cleanup_grace,
            )
            return eng, events

        # Case 1: First-time cancel arrives DURING _cleanup() after fetch succeeded ->
        # must finish closing remote context/browser, release slot, AND raise CancelledError!
        in_ctx_close = asyncio.Event()
        release_ctx_close = asyncio.Event()

        async def slow_ctx_close():
            in_ctx_close.set()
            await release_ctx_close.wait()

        eng1, ev1 = build_engine(context_close_impl=slow_ctx_close, cleanup_grace=2.0)
        try:
            task1 = asyncio.create_task(eng1.fetch(req, cfg))
            await asyncio.wait_for(in_ctx_close.wait(), timeout=2.0)
            assert eng1._active == 1  # Slot MUST remain held while cleanup runs
            task1.cancel()
            await asyncio.sleep(0.03)
            assert eng1._active == 1  # Still held until shielded cleanup finishes
            release_ctx_close.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task1, timeout=2.0)
            assert task1.cancelled()
            assert "context.close:done" in ev1 and "browser.close:done" in ev1
            assert eng1._active == 0
        finally:
            await eng1.aclose()

        # Case 2: Repeated cancellations during _cleanup() ->
        # shielded cleanup still finishes, slot released, CancelledError propagated!
        in_ctx2 = asyncio.Event()

        async def slow_ctx2():
            in_ctx2.set()
            await asyncio.sleep(0.12)

        eng2, ev2 = build_engine(context_close_impl=slow_ctx2, cleanup_grace=2.0)
        try:
            task2 = asyncio.create_task(eng2.fetch(req, cfg))
            await asyncio.wait_for(in_ctx2.wait(), timeout=2.0)
            for _ in range(3):
                task2.cancel()
                await asyncio.sleep(0.02)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task2, timeout=2.0)
            assert task2.cancelled()
            assert "context.close:done" in ev2 and "browser.close:done" in ev2
            assert eng2._active == 0
        finally:
            await eng2.aclose()

        # Case 3: Cleanup step failures (cdp.detach & page.close raise) ->
        # context.close & browser.close STILL run, slot released, primary result intact!
        async def boom_detach():
            raise RuntimeError("detach broken")

        async def boom_page_close():
            raise OSError("page close broken")

        eng3, ev3 = build_engine(cdp_detach_impl=boom_detach, page_close_impl=boom_page_close)
        try:
            res3 = await eng3.fetch(req, cfg)
            assert res3.status_code == 200
            assert "context.close:done" in ev3 and "browser.close:done" in ev3
            assert eng3._active == 0
        finally:
            await eng3.aclose()

        # Case 4: Early cleanup step hangs -> per-step budget moves on so context/browser
        # still close within grace, no hang, and slot released!
        async def hang_forever():
            await asyncio.Event().wait()

        eng4, ev4 = build_engine(page_close_impl=hang_forever, cleanup_grace=0.35)
        try:
            t0 = time.monotonic()
            res4 = await eng4.fetch(req, cfg)
            elapsed = time.monotonic() - t0
            assert res4.status_code == 200
            assert elapsed < 1.0, f"Cleanup hang exceeded grace: {elapsed:.2f}s"
            assert "context.close:done" in ev4 and "browser.close:done" in ev4
            assert eng4._active == 0
        finally:
            await eng4.aclose()

        # Case 5: Cleanup timeout + caller cancellation during hang ->
        # exits bounded, slot released, CancelledError propagated!
        in_hang5 = asyncio.Event()

        async def hang_ctx5():
            in_hang5.set()
            await asyncio.Event().wait()

        eng5, _ = build_engine(context_close_impl=hang_ctx5, cleanup_grace=0.25)
        try:
            t0 = time.monotonic()
            task5 = asyncio.create_task(eng5.fetch(req, cfg))
            await asyncio.wait_for(in_hang5.wait(), timeout=2.0)
            task5.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task5, timeout=2.0)
            assert task5.cancelled()
            assert time.monotonic() - t0 < 1.0
            assert eng5._active == 0
        finally:
            await eng5.aclose()

        # Case 6: First-time cancel during check() browser.close() cleanup ->
        # browser.close completes and check() raises CancelledError!
        in_chk = asyncio.Event()
        rel_chk = asyncio.Event()

        async def slow_browser_close():
            in_chk.set()
            await rel_chk.wait()

        eng6, ev6 = build_engine(browser_close_impl=slow_browser_close, cleanup_grace=2.0)
        try:
            task6 = asyncio.create_task(eng6.check(cfg))
            await asyncio.wait_for(in_chk.wait(), timeout=2.0)
            task6.cancel()
            await asyncio.sleep(0.03)
            rel_chk.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task6, timeout=2.0)
            assert task6.cancelled()
            assert "browser.close:done" in ev6
        finally:
            await eng6.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# H08: Oversize detection race between goto() completion and response.body()
# ---------------------------------------------------------------------------


def test_h08_oversize_race_between_goto_and_response_body():
    async def scenario():
        cfg = {
            "cdp_url": "http://cloak.example.test:9222",
            "geoip": False,
            "connect_timeout": 10,
            "fetch_timeout": 20,
            "max_concurrency": 1,
        }
        req = FetchRequest(
            url="https://rss.nodeseek.com/",
            expected_format="rss",
            website_id="nodeseek",
            accept="application/rss+xml",
            max_bytes=1024,
        )

        # Case 1: goto() resolves BEFORE slow chunked DataReceived crosses max_bytes;
        # response.body() is waiting when DataReceived pushes total over max_bytes ->
        # must abort response.body() immediately with response_too_large!
        body_cancelled = asyncio.Event()

        class StreamingResponse:
            url = "https://rss.nodeseek.com/"
            status = 200
            headers = {"content-type": "application/rss+xml"}

            def __init__(self, cdp):
                self._cdp = cdp

            async def all_headers(self):
                return dict(self.headers)

            async def body(self):
                # Simulate streaming chunk arriving while response.body() waits for loadingFinished
                await asyncio.sleep(0.03)
                self._cdp.emit(
                    "Network.dataReceived",
                    {"requestId": "doc-1", "dataLength": 2048, "encodedDataLength": 0},
                )
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    body_cancelled.set()
                    raise
                return b"never"

        class StreamingPage:
            def __init__(self, cdp):
                self._cdp = cdp

            async def goto(self, url, **kwargs):
                self._cdp.emit(
                    "Network.responseReceived",
                    {"requestId": "doc-1", "type": "Document", "response": {"headers": {}}},
                )
                self._cdp.emit(
                    "Network.dataReceived",
                    {"requestId": "doc-1", "dataLength": 512, "encodedDataLength": 0},
                )
                return StreamingResponse(self._cdp)

            async def close(self):
                pass

        class StreamingContext:
            def __init__(self):
                self.cdp = FakeCdpSession()

            async def route(self, pattern, handler):
                pass

            async def new_page(self):
                return StreamingPage(self.cdp)

            async def new_cdp_session(self, page):
                return self.cdp

            async def close(self):
                pass

        class StreamingBrowser:
            async def new_context(self, **kwargs):
                return StreamingContext()

            async def close(self):
                pass

        async def pw_stream():
            return type(
                "PW",
                (),
                {
                    "chromium": type(
                        "C",
                        (),
                        {
                            "connect_over_cdp": staticmethod(
                                lambda *a, **kw: asyncio.sleep(0, result=StreamingBrowser())
                            )
                        },
                    )(),
                    "stop": staticmethod(lambda: asyncio.sleep(0)),
                },
            )()

        eng = CloakBrowserEngine(transport=_cloak_http_ok(), playwright_factory=pw_stream)
        try:
            t0 = time.monotonic()
            with pytest.raises(SourceFailure) as exc:
                await eng.fetch(req, cfg)
            assert exc.value.code == "response_too_large"
            assert time.monotonic() - t0 < 1.5
            assert body_cancelled.is_set()
            assert eng._active == 0
        finally:
            await eng.aclose()

        # Case 2: Chromium maxResourceBufferSize evicts oversized payload before body() reads ->
        # classified cleanly as response_too_large (not cdp_connect_failed)!
        class EvictedResponse:
            url = "https://rss.nodeseek.com/"
            status = 200
            headers = {"content-type": "application/rss+xml"}

            async def all_headers(self):
                return dict(self.headers)

            async def body(self):
                raise RuntimeError("Protocol error (Network.getResponseBody): Resource was evicted")

        class EvictedPage:
            async def goto(self, url, **kwargs):
                return EvictedResponse()

            async def close(self):
                pass

        class EvictedContext:
            def __init__(self):
                self.cdp = FakeCdpSession()

            async def route(self, pattern, handler):
                pass

            async def new_page(self):
                return EvictedPage()

            async def new_cdp_session(self, page):
                return self.cdp

            async def close(self):
                pass

        class EvictedBrowser:
            async def new_context(self, **kwargs):
                return EvictedContext()

            async def close(self):
                pass

        async def pw_evicted():
            return type(
                "PW",
                (),
                {
                    "chromium": type(
                        "C",
                        (),
                        {
                            "connect_over_cdp": staticmethod(
                                lambda *a, **kw: asyncio.sleep(0, result=EvictedBrowser())
                            )
                        },
                    )(),
                    "stop": staticmethod(lambda: asyncio.sleep(0)),
                },
            )()

        eng2 = CloakBrowserEngine(transport=_cloak_http_ok(), playwright_factory=pw_evicted)
        try:
            with pytest.raises(SourceFailure) as exc2:
                await eng2.fetch(req, cfg)
            assert exc2.value.code == "response_too_large"
            assert eng2._active == 0
        finally:
            await eng2.aclose()

    asyncio.run(scenario())
