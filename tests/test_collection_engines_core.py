"""P0-B tests: unified engine abstraction, HTTPX regression, config validation and 0024 upgrade."""

import asyncio
import json

import httpx
import pytest
from seekbell.collectors.base import (
    ENGINE_CLOAKBROWSER,
    ENGINE_FLARESOLVERR,
    ENGINE_HTTPX,
    FetchRequest,
    engine_availability,
    installed_package_version,
    unwrap_browser_document,
    validate_engine_config,
)
from seekbell.collectors.httpx_engine import HttpxEngine
from seekbell.collectors.manager import CollectionEngineManager, snapshot_engine
from seekbell.config import Settings
from seekbell.db.models import CollectorEngine, WebsiteEngineSettings
from seekbell.db.runtime import create_database_engine, migrate, schema_revision
from seekbell.domain.errors import SourceFailure
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from tests.rss_samples import Chunks, rss


def test_migration_0024_upgrades_existing_0023_atomically_with_httpx_defaults(tmp_path):
    engine = create_database_engine(Settings(data_dir=tmp_path))
    try:
        migrate(engine, "0023_alert_reminders")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO website_installations(website_id, position, hotlist_settings) "
                    "VALUES ('nodeseek', 1, '{}'), ('linuxdo', 2, '{}')"
                )
            )

        def fail_mid_migration(_conn, _cursor, statement, _params, _ctx, _many):
            if "hotlist_snapshots" in statement and "engine_id" in statement:
                raise RuntimeError("synthetic 0024 fault")

        event.listen(engine, "before_cursor_execute", fail_mid_migration)
        with pytest.raises(RuntimeError, match="synthetic 0024 fault"):
            migrate(engine)
        event.remove(engine, "before_cursor_execute", fail_mid_migration)
        assert schema_revision(engine) == "0023_alert_reminders"

        migrate(engine, "0024_collection_engines")
        migrate(engine, "0024_collection_engines")
        assert schema_revision(engine) == "0024_collection_engines"
        migrate(engine)
        assert schema_revision(engine) == "0026_attention_and_drop_manual"
        with Session(engine) as session:
            httpx_row = session.get(CollectorEngine, ENGINE_HTTPX)
            cloak_row = session.get(CollectorEngine, ENGINE_CLOAKBROWSER)
            flare_row = session.get(CollectorEngine, ENGINE_FLARESOLVERR)
            assert httpx_row.enabled is True
            assert cloak_row.enabled is False
            assert cloak_row.config == {
                "cdp_url": "",
                "geoip": False,
                "connect_timeout": 10,
                "fetch_timeout": 60,
                "max_concurrency": 1,
            }
            assert flare_row.enabled is False
            assert flare_row.config == {"url": "", "fetch_timeout": 60}
            nodeseek_eng = session.get(WebsiteEngineSettings, "nodeseek")
            linuxdo_eng = session.get(WebsiteEngineSettings, "linuxdo")
            assert nodeseek_eng.rss_engine_id == ENGINE_HTTPX
            assert nodeseek_eng.hotlist_engine_id == ENGINE_HTTPX
            assert linuxdo_eng.rss_engine_id == ENGINE_HTTPX
            assert linuxdo_eng.hotlist_engine_id == ENGINE_HTTPX
    finally:
        engine.dispose()


def test_engine_config_validation_and_distinct_availability_states():
    # CloakBrowser defaults & connect_timeout <= fetch_timeout invariant.
    cfg = validate_engine_config(
        ENGINE_CLOAKBROWSER,
        {
            "cdp_url": "http://cloakbrowser:9222/",
            "geoip": True,
            "connect_timeout": 15,
            "fetch_timeout": 60,
            "max_concurrency": 2,
        },
        enabled=True,
    )
    assert cfg["cdp_url"] == "http://cloakbrowser:9222"

    with pytest.raises(ValueError, match="连接超时不能大于采集总超时"):
        validate_engine_config(
            ENGINE_CLOAKBROWSER,
            {"cdp_url": "http://cloakbrowser:9222", "connect_timeout": 20, "fetch_timeout": 15},
            enabled=True,
        )

    # Reject userinfo, query string, fragments, non-http schemes.
    for bad_url in (
        "ws://cloakbrowser:9222",
        "http://user:pass@cloakbrowser:9222",
        "http://cloakbrowser:9222?geoip=true",
        "http://cloakbrowser:9222#frag",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_engine_config(ENGINE_CLOAKBROWSER, {"cdp_url": bad_url}, enabled=True)

    # FlareSolverr strips trailing /v1 cleanly.
    flare = validate_engine_config(
        ENGINE_FLARESOLVERR,
        {"url": "http://flaresolverr:8191/v1/", "fetch_timeout": 45},
        enabled=True,
    )
    assert flare == {"url": "http://flaresolverr:8191", "fetch_timeout": 45}

    # Distinct availability states: disabled vs not_configured vs unavailable.
    assert engine_availability(ENGINE_HTTPX, False, {}) == (True, None, None)
    assert engine_availability(ENGINE_CLOAKBROWSER, False, {"cdp_url": "http://cb:9222"})[1] == (
        "engine_disabled"
    )
    assert engine_availability(ENGINE_CLOAKBROWSER, True, {"cdp_url": ""})[1] == (
        "engine_not_configured"
    )
    assert engine_availability("unknown_engine", True, {})[1] == "engine_unavailable"


def test_httpx_engine_fetch_json_html_guard_and_live_version():
    async def run():
        def handler(request):
            if request.url.path == "/rss":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/rss+xml", "Set-Cookie": "secret=1"},
                    stream=Chunks(rss([{"id": 1001}])),
                )
            if request.url.path == "/html-as-json":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html"},
                    stream=Chunks(b"<html><body>Blocked</body></html>"),
                )
            if request.url.path == "/challenge-html":
                return httpx.Response(
                    200,
                    stream=Chunks(b"<!DOCTYPE html><html><title>Just a moment...</title></html>"),
                )
            return httpx.Response(200, stream=Chunks(json.dumps({"ok": True}).encode()))

        engine = HttpxEngine(transport=httpx.MockTransport(handler))
        try:
            check = await engine.check()
            assert check.status == "ok"
            assert check.service_version == installed_package_version("httpx")
            assert check.service_version is not None

            result = await engine.fetch(
                FetchRequest(
                    url="https://rss.nodeseek.com/rss",
                    expected_format="rss",
                    website_id="nodeseek",
                    accept="application/rss+xml",
                )
            )
            assert result.engine == ENGINE_HTTPX
            assert result.status_code == 200
            assert "set-cookie" not in result.headers

            with pytest.raises(SourceFailure) as bad_ct:
                await engine.fetch(
                    FetchRequest(
                        url="https://api.bimg.eu.org/html-as-json",
                        expected_format="json",
                        website_id="nodeseek",
                        accept="application/json",
                    )
                )
            assert bad_ct.value.code == "unexpected_content_type"
            assert bad_ct.value.engine == ENGINE_HTTPX

            with pytest.raises(SourceFailure) as challenge:
                await engine.fetch(
                    FetchRequest(
                        url="https://api.bimg.eu.org/challenge-html",
                        expected_format="json",
                        website_id="nodeseek",
                        accept="application/json",
                    )
                )
            assert challenge.value.code == "access_challenge"
        finally:
            await engine.aclose()

    asyncio.run(run())


def test_manager_enforces_snapshot_availability_and_unwrap_guards(core):
    with Session(core.engine) as session:
        snap = snapshot_engine(session, ENGINE_CLOAKBROWSER)
        assert not snap.available and snap.blocked_code == "engine_disabled"

    async def run():
        manager = CollectionEngineManager()
        try:
            with pytest.raises(SourceFailure) as caught:
                await manager.fetch(
                    ENGINE_CLOAKBROWSER,
                    FetchRequest(
                        url="https://rss.nodeseek.com/",
                        expected_format="rss",
                        website_id="nodeseek",
                        accept="application/rss+xml",
                    ),
                    snapshot=snap,
                )
            assert caught.value.code == "engine_disabled"
        finally:
            await manager.aclose()

    asyncio.run(run())

    # Safe unwrapping accepts Chrome's bare <pre> JSON wrapper and rejects real HTML pages.
    wrapped_json = '<html><head></head><body><pre>{"posts": []}</pre></body></html>'
    assert unwrap_browser_document(wrapped_json, "json") == b'{"posts": []}'
    challenge_page = (
        "<html><head><title>Just a moment...</title></head>"
        "<body><h1>Checking your browser</h1><pre>{}</pre></body></html>"
    )
    assert unwrap_browser_document(challenge_page, "json") is None
    assert unwrap_browser_document(challenge_page, "rss") is None
