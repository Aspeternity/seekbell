"""P0-C tests: CloakBrowser CDP and FlareSolverr HTTP engines with local synthetic fixtures."""

import asyncio
import json

import httpx
import pytest
from seekbell.collectors.base import (
    ENGINE_CLOAKBROWSER,
    ENGINE_FLARESOLVERR,
    FetchRequest,
    installed_package_version,
)
from seekbell.collectors.cloakbrowser_engine import CloakBrowserEngine
from seekbell.collectors.flaresolverr_engine import FlareSolverrEngine
from seekbell.domain.errors import SourceFailure

from tests.rss_samples import Chunks, rss


class FakeCdpSession:
    def __init__(self):
        self.handlers = {}
        self.detached = False

    async def send(self, method, params=None):
        return {}

    def on(self, event, callback):
        self.handlers[event] = callback

    def emit(self, event, params):
        if event in self.handlers:
            self.handlers[event](params)

    async def detach(self):
        self.detached = True


class FakeRequest:
    def __init__(self, url, *, is_nav=False, resource_type="document"):
        self.url = url
        self._is_nav = is_nav
        self.resource_type = resource_type

    def is_navigation_request(self):
        return self._is_nav


class FakeRoute:
    def __init__(self, req):
        self.request = req
        self.decision = None

    async def continue_(self):
        self.decision = "continue"

    async def abort(self, reason=None):
        self.decision = f"abort:{reason}"


class FakeResponse:
    def __init__(self, *, url, status=200, headers=None, body=b""):
        self.url = url
        self.status = status
        self.headers = headers or {}
        self._body = body
        self.body_called = False

    async def all_headers(self):
        return dict(self.headers)

    async def body(self):
        self.body_called = True
        return self._body


class FakePage:
    def __init__(self, goto_impl, cdp):
        self._goto_impl = goto_impl
        self.cdp = cdp
        self.route_handler = None
        self.closed = False

    async def route(self, pattern, handler):
        self.route_handler = handler

    async def goto(self, url, *, wait_until="domcontentloaded", timeout=30000):
        return await self._goto_impl(self, url, timeout)

    async def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, goto_impl, *, foreign=False):
        self.foreign = foreign
        self._goto_impl = goto_impl
        self.pages = []
        self.cdps = []
        self.closed = False

    async def new_page(self):
        cdp = FakeCdpSession()
        page = FakePage(self._goto_impl, cdp)
        self.pages.append(page)
        self.cdps.append(cdp)
        return page

    async def new_cdp_session(self, page):
        return page.cdp

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, goto_impl):
        self._goto_impl = goto_impl
        self.foreign_context = FakeContext(goto_impl, foreign=True)
        self.contexts = [self.foreign_context]
        self.created_contexts = []
        self.closed = False

    async def new_context(self, **kwargs):
        ctx = FakeContext(self._goto_impl)
        self.created_contexts.append(ctx)
        self.contexts.append(ctx)
        return ctx

    async def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self, goto_impl, *, connect_error=None):
        self._goto_impl = goto_impl
        self._connect_error = connect_error
        self.browsers = []
        self.ws_urls = []
        self.stopped = False
        self.chromium = self

    async def connect_over_cdp(self, ws_url, *, timeout=10000):
        self.ws_urls.append((ws_url, timeout))
        if self._connect_error is not None:
            raise self._connect_error
        browser = FakeBrowser(self._goto_impl)
        self.browsers.append(browser)
        return browser

    async def stop(self):
        self.stopped = True


def _cloakserve_transport(
    *,
    root_sequence=None,
    browser_version="HeadlessChrome/158.0.8127.36",
    ws_url="ws://cloakbrowser:9222/devtools/browser/abc-123",
    version_status=200,
    version_body=None,
    queries=None,
):
    root_iter = list(root_sequence) if root_sequence is not None else []

    async def handler(request):
        if queries is not None:
            queries.append(str(request.url))
        if request.url.path == "/":
            if not root_iter:
                return httpx.Response(404)
            item = root_iter.pop(0) if len(root_iter) > 1 else root_iter[0]
            if isinstance(item, Exception):
                raise item
            return httpx.Response(200, json=item)
        if request.url.path == "/json/version":
            if version_status != 200:
                return httpx.Response(version_status, text=version_body or "error")
            return httpx.Response(
                200,
                json={"Browser": browser_version, "webSocketDebuggerUrl": ws_url},
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_cloakbrowser_rss_fetch_geoip_route_security_and_cleanup():
    async def scenario():
        queries = []
        route_checks = []

        async def goto_impl(page, url, timeout):
            # Verify route interceptor enforces host whitelist and SSRF/resource blocking.
            for req, expected in (
                (FakeRequest("https://rss.nodeseek.com/", is_nav=True), "continue"),
                (FakeRequest("https://evil.example/steal", is_nav=True), "abort:blockedbyclient"),
                (
                    FakeRequest("http://127.0.0.1:8000/api", resource_type="xhr"),
                    "abort:blockedbyclient",
                ),
                (
                    FakeRequest("http://169.254.169.254/latest", resource_type="fetch"),
                    "abort:blockedbyclient",
                ),
                (
                    FakeRequest("https://rss.nodeseek.com/logo.png", resource_type="image"),
                    "continue",
                ),
                (
                    FakeRequest(
                        "https://challenges.cloudflare.com/cdn-cgi/x.js", resource_type="script"
                    ),
                    "continue",
                ),
            ):
                r = FakeRoute(req)
                await page.route_handler(r)
                route_checks.append((req.url, r.decision, expected))
            return FakeResponse(
                url=url,
                status=200,
                headers={"Content-Type": "application/rss+xml", "Set-Cookie": "secret=1"},
                body=rss([{"id": 5001}]),
            )

        pw = FakePlaywright(goto_impl)
        engine = CloakBrowserEngine(
            transport=_cloakserve_transport(queries=queries),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
        )
        try:
            res = await engine.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                {
                    "cdp_url": "http://cloakbrowser:9222",
                    "geoip": True,
                    "connect_timeout": 10,
                    "fetch_timeout": 60,
                    "max_concurrency": 1,
                },
            )
            assert res.engine == ENGINE_CLOAKBROWSER
            assert res.status_code == 200
            assert "set-cookie" not in res.headers
            assert res.connect_ms is not None and res.page_ms is not None
            assert queries == ["http://cloakbrowser:9222/json/version?geoip=true"]
            assert all(actual == expected for _, actual, expected in route_checks)

            # Cleanup closed only SeekBell's temporary context/page/cdp and disconnected browser,
            # leaving pre-existing foreign contexts untouched.
            browser = pw.browsers[0]
            assert browser.closed is True
            assert browser.foreign_context.closed is False
            ctx = browser.created_contexts[0]
            assert ctx.closed is True
            assert ctx.pages[0].closed is True
            assert ctx.cdps[0].detached is True
        finally:
            await engine.aclose()
        assert pw.stopped is True

    asyncio.run(scenario())


def test_cloakbrowser_pre_memory_oversize_abort_does_not_call_response_body():
    async def scenario():
        responses = []

        async def goto_impl(page, url, timeout):
            page.cdp.emit(
                "Network.responseReceived",
                {"type": "Document", "requestId": "doc-1", "response": {"headers": {}}},
            )
            page.cdp.emit(
                "Network.dataReceived",
                {"requestId": "doc-1", "dataLength": 600, "encodedDataLength": 600},
            )
            page.cdp.emit(
                "Network.dataReceived",
                {"requestId": "doc-1", "dataLength": 600, "encodedDataLength": 600},
            )
            await asyncio.sleep(0.05)
            resp = FakeResponse(url=url, status=200, body=b"x" * 1200)
            responses.append(resp)
            return resp

        pw = FakePlaywright(goto_impl)
        engine = CloakBrowserEngine(
            transport=_cloakserve_transport(),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
        )
        try:
            with pytest.raises(SourceFailure) as caught:
                await engine.fetch(
                    FetchRequest(
                        url="https://rss.nodeseek.com/",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                        max_bytes=1000,
                    ),
                    {"cdp_url": "http://cloakbrowser:9222", "fetch_timeout": 15},
                )
            assert caught.value.code == "response_too_large"
            assert all(not r.body_called for r in responses)
            assert pw.browsers[0].created_contexts[0].closed is True
        finally:
            await engine.aclose()

    asyncio.run(scenario())


def test_cloakbrowser_concurrency_cancellation_and_error_classification():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_goto(page, url, timeout):
            entered.set()
            await release.wait()
            return FakeResponse(
                url=url,
                status=200,
                headers={"Content-Type": "application/rss+xml"},
                body=rss([{"id": 6001}]),
            )

        pw = FakePlaywright(slow_goto)
        engine = CloakBrowserEngine(
            transport=_cloakserve_transport(),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
            queue_wait_timeout=0.05,
        )
        cfg = {"cdp_url": "http://cloakbrowser:9222", "max_concurrency": 1, "fetch_timeout": 20}
        req = FetchRequest(
            url="https://rss.nodeseek.com/",
            expected_format="rss",
            website_id="nodeseek",
            accept="application/rss+xml",
        )
        try:
            first = asyncio.create_task(engine.fetch(req, cfg))
            await entered.wait()
            # Second concurrent task hits browser_busy cleanly.
            with pytest.raises(SourceFailure) as busy:
                await engine.fetch(req, cfg)
            assert busy.value.code == "browser_busy"

            # Cancelling the in-flight task still cleans up its context/page and frees the slot.
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert pw.browsers[0].created_contexts[0].closed is True
            assert pw.browsers[0].created_contexts[0].pages[0].closed is True
            assert engine._active == 0

            # Subsequent task succeeds after cancellation released the slot.
            release.set()
            ok = await engine.fetch(req, cfg)
            assert ok.status_code == 200
        finally:
            await engine.aclose()

    asyncio.run(scenario())


def test_cloakbrowser_rejects_cross_host_ws_and_detects_license_and_geoip_mismatch():
    async def scenario():
        # Cross-host WebSocket SSRF attempt must fail as cdp_connect_failed.
        pw = FakePlaywright(lambda p, u, t: None)
        ssrf_engine = CloakBrowserEngine(
            transport=_cloakserve_transport(ws_url="ws://evil.example:9222/devtools/browser/x"),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
        )
        try:
            res = await ssrf_engine.check({"cdp_url": "http://cloakbrowser:9222", "geoip": False})
            assert res.status == "error" and res.error_code == "cdp_connect_failed"
            assert res.client_version == installed_package_version("playwright")
        finally:
            await ssrf_engine.aclose()

        # License concurrency limit from /json/version 502/429.
        lic_engine = CloakBrowserEngine(
            transport=_cloakserve_transport(
                version_status=503,
                version_body='{"error": "CloakBrowser Pro: session limit reached (exit code 76)"}',
            ),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
        )
        try:
            res = await lic_engine.check({"cdp_url": "http://cloakbrowser:9222", "geoip": False})
            assert res.status == "error" and res.error_code == "license_concurrency_limit"
        finally:
            await lic_engine.aclose()

        # Existing shared browser without GeoIP while SeekBell wants geoip=True -> mismatch.
        mismatch_engine = CloakBrowserEngine(
            transport=_cloakserve_transport(
                root_sequence=[
                    {
                        "status": "ok",
                        "active": 1,
                        "idle_timeout": 300.0,
                        "processes": {"__default__": {"timezone": None, "locale": None}},
                    },
                    {
                        "status": "ok",
                        "active": 1,
                        "idle_timeout": 300.0,
                        "processes": {"__default__": {"timezone": None, "locale": None}},
                    },
                ],
                browser_version="HeadlessChrome/158.0.8127.36",
            ),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
        )
        try:
            res = await mismatch_engine.check(
                {"cdp_url": "http://cloakbrowser:9222", "geoip": True}
            )
            assert res.status == "ok"
            assert res.browser_version == "HeadlessChrome/158.0.8127.36"
            assert res.geoip_status == "mismatch"
            assert res.shared_browser_running is True
            assert res.idle_timeout == 300.0
        finally:
            await mismatch_engine.aclose()

        # Fresh shared browser started with geoip=True -> active!
        active_engine = CloakBrowserEngine(
            transport=_cloakserve_transport(
                root_sequence=[
                    {"status": "ok", "active": 0, "idle_timeout": 300.0, "processes": {}},
                    {
                        "status": "ok",
                        "active": 1,
                        "idle_timeout": 300.0,
                        "processes": {"__default__": {"timezone": "Asia/Tokyo", "locale": "ja-JP"}},
                    },
                ],
            ),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
        )
        try:
            res = await active_engine.check({"cdp_url": "http://cloakbrowser:9222", "geoip": True})
            assert res.status == "ok"
            assert res.geoip_status == "active"
            assert res.actual_timezone == "Asia/Tokyo"
            assert res.actual_locale == "ja-JP"
        finally:
            await active_engine.aclose()

    asyncio.run(scenario())


def test_flaresolverr_check_fetch_unwrapping_and_error_classification():
    async def scenario():
        requests_seen = []

        async def handler(request):
            requests_seen.append((request.method, str(request.url)))
            if request.method == "GET" and request.url.path == "/":
                return httpx.Response(
                    200,
                    json={"msg": "FlareSolverr is ready!", "version": "3.3.21"},
                )
            body = json.loads(request.content.decode())
            assert body["cmd"] == "request.get"
            assert "returnRawHtml" not in body
            target = body["url"]
            if target.endswith("/wrapped-json"):
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "message": "Challenge solved!",
                        "startTimestamp": 1000,
                        "endTimestamp": 2400,
                        "version": "3.3.21",
                        "solution": {
                            "url": target,
                            "status": 200,
                            "headers": {"Content-Type": "application/json"},
                            "response": (
                                '<html><head></head><body><pre>{"posts":[]}</pre></body></html>'
                            ),
                        },
                    },
                )
            if target.endswith("/wrapped-rss"):
                xml = rss([{"id": 7001}]).decode("utf-8")
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "solution": {
                            "url": target,
                            "status": 200,
                            "headers": {"Content-Type": "application/rss+xml"},
                            "response": (
                                '<html><body><div id="webkit-xml-viewer-source-xml">'
                                f"{xml}</div></body></html>"
                            ),
                        },
                    },
                )
            if target.endswith("/http-429"):
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "solution": {
                            "url": target,
                            "status": 429,
                            "headers": {"Retry-After": "90"},
                            "response": "<html>Too many requests</html>",
                        },
                    },
                )
            if target.endswith("/challenge-html"):
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "solution": {
                            "url": target,
                            "status": 200,
                            "headers": {"Content-Type": "text/html"},
                            "response": (
                                "<!DOCTYPE html><html><head><title>Just a moment...</title>"
                                "</head><body>Checking browser</body></html>"
                            ),
                        },
                    },
                )
            if target.endswith("/api-timeout"):
                return httpx.Response(
                    500,
                    json={"status": "error", "message": "Error: Maximum timeout reached."},
                )
            if target.endswith("/oversize"):
                return httpx.Response(
                    200,
                    stream=Chunks(b"x" * (3 * 1024 * 1024)),
                )
            return httpx.Response(500, text="unexpected")

        engine = FlareSolverrEngine(transport=httpx.MockTransport(handler))
        cfg = {"url": "http://flaresolverr:8191", "fetch_timeout": 30}
        try:
            chk = await engine.check(cfg)
            assert chk.status == "ok" and chk.service_version == "3.3.21"
            assert chk.client_version == installed_package_version("httpx")

            # Wrapped JSON unwrapped cleanly.
            jres = await engine.fetch(
                FetchRequest(
                    url="https://api.bimg.eu.org/wrapped-json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                cfg,
            )
            assert jres.engine == ENGINE_FLARESOLVERR
            assert jres.body == b'{"posts":[]}'
            assert jres.page_ms == 1400

            # Wrapped RSS unwrapped cleanly.
            rres = await engine.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/wrapped-rss",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                cfg,
            )
            assert b"<rss" in rres.body

            # HTTP 200 from FlareSolverr with solution.status=429 must fail with retry_after!
            with pytest.raises(SourceFailure) as rate:
                await engine.fetch(
                    FetchRequest(
                        url="https://linux.do/http-429",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert rate.value.code == "http_429"
            assert rate.value.retry_after == 90
            assert rate.value.http_status == 429

            # HTML challenge page returned as 200 must never pass as RSS/JSON!
            with pytest.raises(SourceFailure) as chal:
                await engine.fetch(
                    FetchRequest(
                        url="https://linux.do/challenge-html",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert chal.value.code == "access_challenge"

            # FlareSolverr timeout error classified as page_load_timeout.
            with pytest.raises(SourceFailure) as tmo:
                await engine.fetch(
                    FetchRequest(
                        url="https://linux.do/api-timeout",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert tmo.value.code == "page_load_timeout"

            # Streaming oversize envelope aborted before full memory buffering.
            with pytest.raises(SourceFailure) as big:
                await engine.fetch(
                    FetchRequest(
                        url="https://linux.do/oversize",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                        max_bytes=1024,
                    ),
                    cfg,
                )
            assert big.value.code == "response_too_large"
        finally:
            await engine.aclose()

    asyncio.run(scenario())


def test_rc2_p0_01_flaresolverr_chromium118_json_xml_cdata_bom_and_challenge():
    """Verify Chrome 118+ JSON wrapper, XML Viewer CDATA </div>, BOM, and 403 challenge."""
    from seekbell.collectors.rss import parse_rss

    async def scenario():
        xml_with_div = (
            "\ufeff<?xml version='1.0' encoding='UTF-8'?>"
            "<rss version='2.0'><channel><title>T</title><item>"
            "<guid>8801</guid><title>Post With HTML Div</title>"
            "<link>https://nodeseek.com/post-8801-1</link>"
            "<description><![CDATA[<div class='quote'>"
            "Hello <div>nested</div></div>]]></description>"
            "</item></channel></rss>"
        )

        async def handler(request):
            body = json.loads(request.content.decode())
            target = body["url"]
            if target.endswith("/chrome118-json"):
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "solution": {
                            "url": target,
                            "status": 200,
                            "headers": {"Content-Type": "application/json"},
                            "response": (
                                '<html><head><meta name="color-scheme" content="light dark">'
                                "</head><body><pre>\ufeff"
                                '{"updated_at":1700000000,"posts":[{"post":{"id":1,"title":"A"}}]}'
                                '</pre><div class="json-formatter-container"></div></body></html>'
                            ),
                        },
                    },
                )
            if target.endswith("/xml-viewer-cdata"):
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "solution": {
                            "url": target,
                            "status": 200,
                            "headers": {"Content-Type": "application/rss+xml"},
                            "response": (
                                "<html><head></head><body>"
                                '<div id="webkit-xml-viewer-source-xml">'
                                f"{xml_with_div}"
                                '</div><div class="header"><span>XML Tree</span></div>'
                                "</body></html>"
                            ),
                        },
                    },
                )
            if target.endswith("/fake-html-with-formatter-text"):
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "solution": {
                            "url": target,
                            "status": 200,
                            "headers": {"Content-Type": "text/html"},
                            "response": (
                                '<html><body><pre>{"a":1}</pre>'
                                '<div class="json-formatter-container">Real page text</div>'
                                "</body></html>"
                            ),
                        },
                    },
                )
            if target.endswith("/http-403-challenge"):
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "solution": {
                            "url": target,
                            "status": 403,
                            "headers": {"Content-Type": "text/html", "Retry-After": "45"},
                            "response": (
                                "<!DOCTYPE html><html><head><title>Just a moment...</title>"
                                "</head><body>Checking browser</body></html>"
                            ),
                        },
                    },
                )
            if target.endswith("/solver-challenge-timeout"):
                return httpx.Response(
                    500,
                    json={
                        "status": "error",
                        "message": (
                            "Error: Error solving the challenge. Timeout after 10.0 seconds."
                        ),
                    },
                )
            return httpx.Response(500)

        engine = FlareSolverrEngine(transport=httpx.MockTransport(handler))
        cfg = {"url": "http://flaresolverr:8191", "fetch_timeout": 30}
        try:
            jres = await engine.fetch(
                FetchRequest(
                    url="https://api.bimg.eu.org/chrome118-json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                cfg,
            )
            parsed = json.loads(jres.body.decode("utf-8"))
            assert parsed["posts"][0]["post"]["title"] == "A"

            rres = await engine.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/xml-viewer-cdata",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                cfg,
            )
            feed = parse_rss(rres.body)
            assert len(feed.entries) == 1
            assert feed.entries[0].title == "Post With HTML Div"
            assert "nested" in (feed.entries[0].summary or "")

            with pytest.raises(SourceFailure) as bad_html:
                await engine.fetch(
                    FetchRequest(
                        url="https://api.bimg.eu.org/fake-html-with-formatter-text",
                        expected_format="json",
                        website_id="nodeseek",
                        accept="application/json",
                    ),
                    cfg,
                )
            assert bad_html.value.code == "unexpected_content_type"

            with pytest.raises(SourceFailure) as chal403:
                await engine.fetch(
                    FetchRequest(
                        url="https://linux.do/http-403-challenge",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert chal403.value.code == "access_challenge"
            assert chal403.value.http_status == 403
            assert chal403.value.retry_after == 45

            with pytest.raises(SourceFailure) as solver_chal:
                await engine.fetch(
                    FetchRequest(
                        url="https://linux.do/solver-challenge-timeout",
                        expected_format="rss",
                        website_id="linuxdo",
                        accept="application/rss+xml",
                    ),
                    cfg,
                )
            assert solver_chal.value.code == "access_challenge"
            assert solver_chal.value.http_status is None
        finally:
            await engine.aclose()

    asyncio.run(scenario())


def test_rc2_p0_01_cloakbrowser_no_viewport_and_subframe_routing():
    """Verify CloakBrowser uses no_viewport=True and separates main/subframe routing."""

    async def scenario():
        seen_context_kwargs = []

        class RecordingBrowser(FakeBrowser):
            async def new_context(self, **kwargs):
                seen_context_kwargs.append(dict(kwargs))
                return await super().new_context(**kwargs)

        class RecordingPW(FakePlaywright):
            async def connect_over_cdp(self, ws_url, *, timeout=10000):
                b = RecordingBrowser(self._goto_impl)
                self.browsers.append(b)
                return b

        async def goto_impl(page, url, timeout):
            return FakeResponse(
                url=url,
                status=200,
                headers={"Content-Type": "application/rss+xml"},
                body=b"\xef\xbb\xbf" + rss([{"id": 9102}]),
            )

        pw = RecordingPW(goto_impl)
        eng = CloakBrowserEngine(
            transport=_cloakserve_transport(),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
        )
        try:
            res = await eng.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                {"cdp_url": "http://cloakbrowser:9222", "fetch_timeout": 20},
            )
            assert res.status_code == 200
            assert not res.body.startswith(b"\xef\xbb\xbf")
            assert seen_context_kwargs and seen_context_kwargs[0].get("no_viewport") is True

            assert not eng._route_allowed(
                "https://rss.nodeseek.com/",
                "https://cdn.nodeseek.com/frame",
                is_nav=True,
                res_type="document",
                is_main_frame=True,
            )
            assert eng._route_allowed(
                "https://rss.nodeseek.com/",
                "https://cdn.nodeseek.com/frame",
                is_nav=True,
                res_type="document",
                is_main_frame=False,
            )
            assert eng._route_allowed(
                "https://rss.nodeseek.com/",
                "https://cdn.example/frame",
                is_nav=True,
                res_type="document",
                is_main_frame=False,
            )
            assert "service_workers" not in seen_context_kwargs[0]
            assert not eng._route_allowed(
                "https://rss.nodeseek.com/",
                "http://127.0.0.1:8080/admin",
                is_nav=True,
                res_type="document",
                is_main_frame=False,
            )
        finally:
            await eng.aclose()

    asyncio.run(scenario())


def test_flaresolverr_and_cloakbrowser_valid_data_first_even_with_challenge_title_or_header():
    """HTTP 200 valid RSS/JSON succeeds despite leftover cf-mitigated header or challenge text."""

    async def scenario():
        challenge_title_rss = rss(
            [{"id": 9801, "title": "Just a moment... cf-chl-opt discussion", "author": "alice"}]
        ).decode("utf-8")
        challenge_title_json = (
            '<html><body><pre>{"items": [{"title": "Just a moment... cf-chl-opt"}]}'
            "</pre></body></html>"
        )

        # 1. FlareSolverr: HTTP 200 valid RSS with leftover cf-mitigated header -> SUCCESS
        def flare_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            if request.url.path == "/v1" and payload["url"].endswith("/rss.xml"):
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "startTimestamp": 1000,
                        "endTimestamp": 1200,
                        "solution": {
                            "url": payload["url"],
                            "status": 200,
                            "headers": {
                                "content-type": "application/rss+xml",
                                "cf-mitigated": "challenge",
                            },
                            "response": challenge_title_rss,
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "startTimestamp": 1000,
                    "endTimestamp": 1200,
                    "solution": {
                        "url": payload["url"],
                        "status": 200,
                        "headers": {"content-type": "text/html"},
                        "response": challenge_title_json,
                    },
                },
            )

        flare = FlareSolverrEngine(transport=httpx.MockTransport(flare_handler))
        try:
            r_rss = await flare.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/rss.xml",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                ),
                {"url": "http://flaresolverr:8191", "fetch_timeout": 30},
            )
            assert r_rss.status_code == 200 and b"9801" in r_rss.body

            r_json = await flare.fetch(
                FetchRequest(
                    url="https://api.bimg.eu.org/hot.json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                {"url": "http://flaresolverr:8191", "fetch_timeout": 30},
            )
            assert r_json.status_code == 200 and json.loads(r_json.body)["items"][0][
                "title"
            ].startswith("Just a moment")
        finally:
            await flare.aclose()

        # 2. CloakBrowser: HTTP 200 wrapped JSON containing challenge keywords -> SUCCESS
        async def goto_impl(page, url, timeout):
            return FakeResponse(
                url=url,
                status=200,
                headers={"Content-Type": "text/html", "cf-mitigated": "challenge"},
                body=challenge_title_json.encode("utf-8"),
            )

        pw = FakePlaywright(goto_impl)
        cloak = CloakBrowserEngine(
            transport=_cloakserve_transport(),
            playwright_factory=lambda: asyncio.sleep(0, result=pw),
        )
        try:
            res = await cloak.fetch(
                FetchRequest(
                    url="https://api.bimg.eu.org/hot.json",
                    expected_format="json",
                    website_id="nodeseek",
                    accept="application/json",
                ),
                {"cdp_url": "http://cloakbrowser:9222", "fetch_timeout": 20},
            )
            assert res.status_code == 200
            assert json.loads(res.body)["items"][0]["title"] == "Just a moment... cf-chl-opt"
        finally:
            await cloak.aclose()

    asyncio.run(scenario())
