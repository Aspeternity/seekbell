import asyncio
import copy
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from seekbell.api.sending import services
from seekbell.config import Settings
from seekbell.db.models import DeliveredPost, Outbox
from seekbell.db.runtime import create_database_engine, migrate, schema_revision
from seekbell.domain.delivery import SendResult
from seekbell.main import create_app
from seekbell.notifiers.registry import NotifierRegistry
from seekbell.services.configuration import Configuration
from seekbell.services.target_testing import ConfiguredTargetTesting
from sqlalchemy import event, inspect, select, text
from sqlalchemy.orm import Session

from tests.history_helpers import PRIVATE, seed_history
from tests.notifier_helpers import CONFIGS
from tests.test_management import authenticate
from tests.test_notifier_smtp import SMTPServer, install


class Probe:
    def __init__(self, result="success", delay=0):
        self.result, self.delay, self.calls = result, delay, []
        self.gate: asyncio.Event | None = None

    async def send(self, snapshot, payload):
        self.calls.append((copy.deepcopy(snapshot), copy.deepcopy(payload)))
        gate = self.gate
        if gate is not None:
            await gate.wait()
        elif self.delay:
            await asyncio.sleep(self.delay)
        if self.result == "exception":
            raise OSError(PRIVATE)
        return SendResult(status=self.result)


@pytest.fixture
def sending(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, static_dir=tmp_path / "static"))
    with TestClient(app) as client:
        authenticate(client)
        ids = seed_history(app.state.engine, app.state.vault)
        config = Configuration(app.state.engine, app.state.vault)
        config.update_target(ids["target"], name="当前目标名称", config={}, enabled=True)
        probe = Probe()
        tests = ConfiguredTargetTesting(app.state.engine, {"webhook": probe})
        app.dependency_overrides[services] = lambda: tests
        yield app, client, ids, probe


def intent(client, key, *, request_id=None):
    base = f"/api/manage/targets/{key}/test"
    response = client.get(base + "-preview")
    assert response.status_code == 200, response.text
    return base, {"request_id": request_id or str(uuid4()), "revision": response.json()["revision"]}


def test_removed_manual_resend_endpoints_return_404(sending):
    _, client, ids, _ = sending
    assert client.get(f"/api/manage/deliveries/{ids['sent']}/resend-preview").status_code == 404
    assert (
        client.post(
            f"/api/manage/deliveries/{ids['sent']}/resend",
            json={"request_id": str(uuid4()), "revision": 1},
        ).status_code
        == 404
    )
    assert client.get("/api/manage/history/manual").status_code == 404


@pytest.mark.parametrize("kind", ["telegram", "bark", "smtp", "webhook"])
def test_test_endpoint_runs_configured_channels_even_when_disabled(sending, monkeypatch, kind):
    app, client, ids, probe = sending
    config = Configuration(app.state.engine, app.state.vault)
    key = config.create_target("合成渠道", kind=kind, config=CONFIGS[kind], enabled=False)
    server = SMTPServer()
    install(monkeypatch, server)
    calls = []

    def handle(request):
        calls.append(request)
        if kind == "telegram":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        return httpx.Response(200, json={"code": 200, "ok": True})

    class EndpointTester:
        async def run(self, target_id, **kwargs):
            registry = NotifierRegistry(app.state.vault, http_transport=httpx.MockTransport(handle))
            try:
                return await ConfiguredTargetTesting(app.state.engine, registry.notifiers).run(
                    target_id, **kwargs
                )
            finally:
                await registry.aclose()

    app.dependency_overrides[services] = lambda: EndpointTester()
    base, body = intent(client, key)
    response = client.post(base, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "success"
    assert (len(server.calls) > 0) if kind == "smtp" else (len(calls) == 1)
    with Session(app.state.engine) as session:
        assert session.scalar(select(text("count(*)")).select_from(Outbox)) == 24
        assert session.scalar(select(text("count(*)")).select_from(DeliveredPost)) == 2


@pytest.mark.parametrize("result", ["transient_error", "permanent_error", "unknown", "exception"])
def test_explicit_test_failures_do_not_retry_or_touch_automatic_records(sending, result):
    app, client, ids, probe = sending
    probe.result = result
    base, body = intent(client, ids["target"])
    response = client.post(base, json=body)
    assert response.status_code == 200
    assert response.json()["result"] == ("unknown" if result == "exception" else result)
    assert client.post(base, json=body).json()["id"] == body["request_id"]
    assert len(probe.calls) == 1
    with Session(app.state.engine) as session:
        assert session.get(Outbox, ids["failed"]).status == "failed"
        assert session.get(DeliveredPost, ("nodeseek", "8002", ids["target"])) is None


def test_authentication_csrf_origin_missing_target_and_revision_are_checked(sending):
    app, client, ids, probe = sending
    base, body = intent(client, ids["target"])
    assert client.post(base, json=body, headers={"X-CSRF-Token": ""}).status_code == 403
    assert (
        client.post(base, json=body, headers={"Origin": "https://other.example.test"}).status_code
        == 403
    )
    assert client.post(base, json={**body, "revision": 0}).status_code == 422
    assert client.post(base, json={**body, "request_id": "bad"}).status_code == 422
    assert client.post(base, json={**body, "config": PRIVATE}).status_code == 422
    assert client.get("/api/manage/targets/missing/test-preview").status_code == 404
    Configuration(app.state.engine, app.state.vault).update_target(
        ids["target"], name="changed", config={}
    )
    assert client.post(base, json=body).status_code == 409
    assert not probe.calls
    client.post("/api/auth/logout")
    assert client.post(base, json=body).status_code == 401


def test_reused_request_id_is_bound_to_the_original_target(sending):
    app, client, ids, probe = sending
    test_base, test_body = intent(client, ids["target"])
    assert client.post(test_base, json=test_body).status_code == 200
    key = Configuration(app.state.engine, app.state.vault).create_target(
        "another", kind="webhook", config=CONFIGS["webhook"]
    )
    assert client.post(f"/api/manage/targets/{key}/test", json=test_body).status_code == 409
    assert len(probe.calls) == 1


def test_concurrent_duplicate_requests_dispatch_once_and_gate_is_bounded(sending):
    app, client, ids, probe = sending
    base, body = intent(client, ids["target"])
    csrf = client.headers["X-CSRF-Token"]
    cookie = client.cookies.get("seekbell_session")

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-CSRF-Token": csrf, "Cookie": "seekbell_session=" + cookie},
        ) as concurrent:
            first_gate = asyncio.Event()
            probe.gate = first_gate
            first = asyncio.create_task(concurrent.post(base, json=body))
            try:
                while not probe.calls:
                    await asyncio.sleep(0.001)
                duplicate = await concurrent.post(base, json=body)
                assert duplicate.status_code == 200
                assert duplicate.json()["finished_at"] is None
            finally:
                first_gate.set()
            assert (await first).status_code == 200

            bounded_gate = asyncio.Event()
            probe.gate = bounded_gate
            a = asyncio.create_task(
                concurrent.post(base, json={**body, "request_id": str(uuid4())})
            )
            b = asyncio.create_task(
                concurrent.post(base, json={**body, "request_id": str(uuid4())})
            )
            try:
                while len(probe.calls) < 3:
                    await asyncio.sleep(0.001)
                rejected = await concurrent.post(base, json={**body, "request_id": str(uuid4())})
                assert rejected.status_code == 429
            finally:
                bounded_gate.set()
            responses = await asyncio.gather(a, b)
            assert [response.status_code for response in responses] == [200, 200]

    asyncio.run(asyncio.wait_for(run(), timeout=5))
    assert len(probe.calls) == 3


def test_timeout_and_cancellation_leave_durable_unknown_evidence(sending):
    app, client, ids, probe = sending
    tester = ConfiguredTargetTesting(app.state.engine, {"webhook": probe}, timeout=0.01)

    async def run():
        probe.gate = asyncio.Event()
        key = await tester.run(ids["target"])
        assert tester.get_result(key)["result"] == "unknown"
        key2 = str(uuid4())
        tester.timeout = 1
        task = asyncio.create_task(tester.run(ids["target"], key=key2))
        while len(probe.calls) < 2:
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert tester.get_result(key2)["finished_at"] is None
        await tester.run(ids["target"], key=key2)
        assert len(probe.calls) == 2

    asyncio.run(asyncio.wait_for(run(), timeout=5))


def test_migration_0026_adds_acknowledged_at_drops_manual_and_rolls_back(tmp_path):
    engine = create_database_engine(Settings(data_dir=tmp_path))
    try:
        migrate(engine, "0025_runtime_state_cycles")
        assert "manual_deliveries" in inspect(engine).get_table_names()

        def fail(c, cu, statement, p, ctx, many):
            if "DROP TABLE manual_deliveries" in statement:
                raise RuntimeError("synthetic 0026 migration failure")

        event.listen(engine, "before_cursor_execute", fail)
        with pytest.raises(RuntimeError):
            migrate(engine)
        event.remove(engine, "before_cursor_execute", fail)
        assert schema_revision(engine) == "0025_runtime_state_cycles"
        assert "manual_deliveries" in inspect(engine).get_table_names()

        migrate(engine)
        migrate(engine)
        assert schema_revision(engine) == "0026_attention_and_drop_manual"
        assert "manual_deliveries" not in inspect(engine).get_table_names()
        cols = {col["name"] for col in inspect(engine).get_columns("outbox")}
        assert "acknowledged_at" in cols
    finally:
        engine.dispose()


def test_test_evidence_survives_service_restart_without_repeating_send(tmp_path):
    settings = Settings(data_dir=tmp_path, static_dir=tmp_path / "static")
    app = create_app(settings)
    probe = Probe()
    with TestClient(app) as client:
        authenticate(client)
        ids = seed_history(app.state.engine, app.state.vault)
        app.dependency_overrides[services] = lambda: ConfiguredTargetTesting(
            app.state.engine, {"webhook": probe}
        )
        base, body = intent(client, ids["target"])
        original = client.post(base, json=body).json()
    restarted_app = create_app(settings)
    with TestClient(restarted_app) as restarted:
        authenticate(restarted, setup=False)
        restarted_app.dependency_overrides[services] = lambda: ConfiguredTargetTesting(
            restarted_app.state.engine, {"webhook": probe}
        )
        response = restarted.get("/api/manage/history/tests/" + original["id"])
        assert response.status_code == 200 and response.json()["result"] == "success"
        assert restarted.post(base, json=body).json()["id"] == original["id"]
    assert len(probe.calls) == 1
