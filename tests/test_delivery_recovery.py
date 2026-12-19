"""End-to-end and unit tests for notification delivery recovery loop."""

import asyncio
import logging
import time
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from seekbell.config import Settings
from seekbell.db.models import (
    AlertDelivery,
    DeliveredPost,
    DeliveryAttempt,
    NotificationTarget,
    Outbox,
    SeenPost,
    SystemEvent,
    SystemState,
)
from seekbell.db.transactions import write_session
from seekbell.domain.delivery import DEFAULT_RETRY_DELAYS, DeliveryPolicy, SendResult
from seekbell.main import create_app
from seekbell.notifiers.configs import validate_config
from seekbell.notifiers.http import HTTPNotifier
from seekbell.notifiers.registry import NotifierRegistry
from seekbell.notifiers.smtp import SMTP_TIMEOUT, SMTPNotifier
from seekbell.services.alerts import AlertWorker, get_settings, observe, update_settings
from seekbell.services.configuration import Configuration
from seekbell.services.delivery import IDLE_PROBE_DELAYS, DeliveryWorker
from seekbell.services.manual_sending import ConfiguredTargetTesting, ManualSending
from seekbell.services.operations import problem_detail, problem_history, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.notifier_helpers import CONFIGS
from tests.runtime_helpers import PassiveRuntime
from tests.test_management import authenticate
from tests.test_notifier_smtp import SMTPServer, install
from tests.test_operations_status import AT, QUIET_HOTLISTS, running


def test_default_delivery_policy_covers_network_switch_window():
    policy = DeliveryPolicy()
    assert policy.max_attempts == 8
    assert policy.send_timeout_seconds == 10
    delays = [policy.retry_delay(attempt, None) for attempt in range(1, policy.max_attempts)]
    assert tuple(delays) == DEFAULT_RETRY_DELAYS
    assert sum(delays) >= 700
    assert policy.retry_delay(1, 90) == 90
    # Explicit custom exponential backoff still behaves identically.
    custom = DeliveryPolicy(max_attempts=3, base_backoff=4, max_backoff=20)
    assert [custom.retry_delay(i, None) for i in (1, 2, 3, 4)] == [4, 8, 16, 20]
    with pytest.raises(ValueError, match="retry schedule"):
        DeliveryPolicy(retry_delays=())
    with pytest.raises(ValueError, match="retry schedule"):
        DeliveryPolicy(retry_delays=(-1,))


def test_http_and_smtp_connect_timeouts_are_relaxed():
    notifier = HTTPNotifier("telegram")
    try:
        assert notifier.client.timeout.connect == 6
        assert notifier.client.timeout.read == 9
    finally:
        asyncio.run(notifier.aclose())
    assert SMTP_TIMEOUT == 6


def test_telegram_and_bark_read_only_probes_and_webhook_no_probe(caplog):
    caplog.set_level(logging.DEBUG)
    requests = []

    def handle(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.headers["accept-encoding"] == "identity"
        assert "cookie" not in request.headers
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 42, "is_bot": True}})
        if request.url.path.endswith("/ping"):
            return httpx.Response(200, json={"code": 200, "message": "pong"})
        raise AssertionError(f"Unexpected path {request.url.path}")

    async def run():
        tg = HTTPNotifier("telegram", transport=httpx.MockTransport(handle))
        bark = HTTPNotifier("bark", transport=httpx.MockTransport(handle))
        webhook = HTTPNotifier("webhook", transport=httpx.MockTransport(handle))
        try:
            tg_res = await tg.probe(validate_config("telegram", CONFIGS["telegram"]))
            bark_res = await bark.probe(validate_config("bark", CONFIGS["bark"]))
            wh_res = await webhook.probe(validate_config("webhook", CONFIGS["webhook"]))
            return tg_res, bark_res, wh_res
        finally:
            await tg.aclose()
            await bark.aclose()
            await webhook.aclose()

    tg_res, bark_res, wh_res = asyncio.run(run())
    assert tg_res == SendResult(status="success", code="telegram_accepted")
    assert bark_res == SendResult(status="success", code="bark_accepted")
    assert wh_res is None
    assert len(requests) == 2
    assert requests[0].url.path.endswith("/bot123456:synthetic-secret/getMe")
    assert str(requests[1].url) == "http://192.168.1.2:8080/bark/ping"
    assert "synthetic-secret" not in caplog.text


@pytest.mark.parametrize(
    ("kind", "response", "expected_status", "expected_code"),
    [
        ("telegram", httpx.Response(401), "permanent_error", "http_rejected"),
        (
            "telegram",
            httpx.Response(200, json={"ok": False, "error_code": 401}),
            "permanent_error",
            "telegram_rejected",
        ),
        (
            "telegram",
            httpx.Response(
                200, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 90}}
            ),
            "transient_error",
            "telegram_retry",
        ),
        (
            "bark",
            httpx.Response(503, headers={"Retry-After": "45"}),
            "transient_error",
            "http_retry",
        ),
        ("bark", httpx.Response(200, json={"code": 500}), "transient_error", "bark_retry"),
        ("bark", httpx.Response(200, content=b"not-json"), "unknown", "invalid_response"),
    ],
)
def test_http_probe_error_matrix(kind, response, expected_status, expected_code):
    async def run():
        notifier = HTTPNotifier(kind, transport=httpx.MockTransport(lambda _: response))
        try:
            return await notifier.probe(validate_config(kind, CONFIGS[kind]))
        finally:
            await notifier.aclose()

    result = asyncio.run(run())
    assert result.status == expected_status
    assert result.code == expected_code


def test_http_probe_connect_error_is_transient():
    def fail(request):
        raise httpx.ConnectTimeout("timeout", request=request)

    async def run():
        notifier = HTTPNotifier("telegram", transport=httpx.MockTransport(fail))
        try:
            return await notifier.probe(validate_config("telegram", CONFIGS["telegram"]))
        finally:
            await notifier.aclose()

    result = asyncio.run(run())
    assert result == SendResult(status="transient_error", code="http_connect")


@pytest.mark.parametrize("security", ["tls", "starttls", "plain"])
def test_smtp_probe_connects_and_authenticates_without_sending(monkeypatch, security):
    server = SMTPServer()
    install(monkeypatch, server)
    config = validate_config(
        "smtp", {**CONFIGS["smtp"], "security": security, "allow_insecure": security == "plain"}
    )
    result = asyncio.run(SMTPNotifier().probe(config))
    assert result == SendResult(status="success", code="smtp_accepted")
    assert not any(call[0] == "data" for call in server.calls)
    assert server.calls[-1] == ("close",)
    assert any(call[0] == "starttls" for call in server.calls) == (security == "starttls")


def test_smtp_probe_classifies_connect_and_auth_errors(monkeypatch):
    config = validate_config("smtp", CONFIGS["smtp"])
    server = SMTPServer(error=TimeoutError("timeout"), phase="login")
    install(monkeypatch, server)
    assert asyncio.run(SMTPNotifier().probe(config)) == SendResult(
        status="transient_error", code="smtp_connect"
    )
    auth_server = SMTPServer(
        error=pytest.importorskip("smtplib").SMTPAuthenticationError(535, b"no"), phase="login"
    )
    install(monkeypatch, auth_server)
    assert asyncio.run(SMTPNotifier().probe(config)) == SendResult(
        status="permanent_error", code="smtp_rejected"
    )


def _seed_failed_delivery(
    engine,
    target_id,
    *,
    at=AT - 60,
    code="http_connect",
    status_value="failed",
    post_id="rec-1",
):
    with write_session(engine) as session:
        target = session.get(NotificationTarget, target_id)
        if session.get(SeenPost, ("nodeseek", post_id)) is None:
            session.add(
                SeenPost(website_id="nodeseek", external_post_id=post_id, first_seen_at=at - 20)
            )
            session.flush()
        event = Outbox(
            id="ev-rec-" + str(uuid4())[:8],
            website_id="nodeseek",
            external_post_id=post_id,
            target_id=target_id,
            target_snapshot={"id": target.id, "kind": target.kind, "revision": target.revision},
            payload={
                "schema_version": 1,
                "event_id": "x",
                "post": {"title": "t", "url": "https://www.nodeseek.com/post-1-1"},
                "matched_tasks": [],
            },
            status=status_value,
            attempt_count=8 if status_value == "failed" else 1,
            available_at=at + 60,
            created_at=at - 10,
            completed_at=at if status_value == "failed" else None,
        )
        session.add(event)
        session.flush()
        session.add(
            DeliveryAttempt(
                event_id=event.id,
                sequence=1,
                lease_token="tok-" + event.id,
                started_at=at - 2,
                finished_at=at,
                result="transient_error",
                error_code=code,
            )
        )
        fault_id = observe(
            session,
            "delivery:" + target_id,
            True,
            label="自动通知：" + target.name,
            code=code,
            at=at,
        )
        return event.id, fault_id


class _ProbeStub:
    def __init__(self, result):
        self.result = result
        self.send_calls = 0
        self.probe_calls = 0

    async def send(self, snapshot, payload):
        self.send_calls += 1
        return self.result

    async def probe(self, snapshot):
        self.probe_calls += 1
        return self.result


def test_target_test_and_manual_resend_clear_delivery_fault_and_preserve_dedupe(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        cfg = Configuration(app.state.engine, app.state.vault)
        target_id = cfg.create_target(
            "Webhook Rec", kind="webhook", config=CONFIGS["webhook"], enabled=True
        )
        event_id, _ = _seed_failed_delivery(app.state.engine, target_id, at=AT - 120)

        # 1. Target test failure does NOT clear the fault.
        fail_stub = _ProbeStub(SendResult(status="transient_error", code="http_connect"))
        tester = ConfiguredTargetTesting(
            app.state.engine, {"webhook": fail_stub}, clock=lambda: AT - 50
        )
        asyncio.run(tester.run(target_id))
        with Session(app.state.engine) as session:
            assert session.get(SystemState, "delivery:" + target_id).fault is True

        # 2. Target test success clears the fault and records recovery.
        ok_stub = _ProbeStub(SendResult(status="success", code="webhook_accepted"))
        tester_ok = ConfiguredTargetTesting(
            app.state.engine, {"webhook": ok_stub}, clock=lambda: AT - 10
        )
        asyncio.run(tester_ok.run(target_id))
        with Session(app.state.engine) as session:
            state = session.get(SystemState, "delivery:" + target_id)
            assert state.fault is False and state.updated_at == AT - 10
            rec = session.scalar(
                select(SystemEvent).where(
                    SystemEvent.component == "delivery:" + target_id,
                    SystemEvent.generation == state.generation,
                    SystemEvent.phase == "recovery",
                )
            )
            assert rec is not None and rec.at == AT - 10

        # Operations center now shows zero problems and recovered_at on target row.
        snap = status(app.state.engine, running(), QUIET_HOTLISTS, at=AT)
        assert snap["problems"] == []
        row = next(item for item in snap["targets"] if item["id"] == target_id)
        assert row["fault"] is False
        assert row["recovered_at"] == AT - 10
        assert row["reset_at"] is None

        # 3. New fault -> manual resend success clears fault without touching Outbox/DeliveredPost.
        event_id2, _ = _seed_failed_delivery(
            app.state.engine, target_id, at=AT + 10, post_id="rec-2"
        )
        manual = ManualSending(app.state.engine, {"webhook": ok_stub}, clock=lambda: AT + 50)
        asyncio.run(manual.run(event_id2))
        with Session(app.state.engine) as session:
            state = session.get(SystemState, "delivery:" + target_id)
            assert state.fault is False and state.updated_at == AT + 50
            assert session.get(Outbox, event_id2).status == "failed"
            assert session.get(DeliveredPost, ("nodeseek", "rec-2", target_id)) is None


def test_stale_test_started_before_newer_fault_cannot_clear_it(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        cfg = Configuration(app.state.engine, app.state.vault)
        target_id = cfg.create_target(
            "TG", kind="telegram", config=CONFIGS["telegram"], enabled=True
        )
        _seed_failed_delivery(app.state.engine, target_id, at=AT - 100)

        now = [AT - 50]
        gate = asyncio.Event()
        entered = asyncio.Event()

        class BlockingNotifier:
            async def send(self, snapshot, payload):
                entered.set()
                await gate.wait()
                return SendResult(status="success", code="telegram_accepted")

        tester = ConfiguredTargetTesting(
            app.state.engine, {"telegram": BlockingNotifier()}, clock=lambda: now[0]
        )

        async def scenario():
            task = asyncio.create_task(tester.run(target_id))
            await entered.wait()
            # While the test is in-flight, target recovers and then hits a NEW fault at AT - 20.
            with write_session(app.state.engine) as session:
                observe(session, "delivery:" + target_id, False, label="自动通知：TG", at=AT - 40)
                observe(
                    session,
                    "delivery:" + target_id,
                    True,
                    label="自动通知：TG",
                    code="http_connect",
                    at=AT - 20,
                )
            now[0] = AT - 10
            gate.set()
            await task

        asyncio.run(scenario())
        with Session(app.state.engine) as session:
            assert session.get(SystemState, "delivery:" + target_id).fault is True


def test_idle_probe_recovers_telegram_fault_with_backoff_and_skips_healthy_or_busy(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        cfg = Configuration(app.state.engine, app.state.vault)
        tg_id = cfg.create_target("TG", kind="telegram", config=CONFIGS["telegram"], enabled=True)
        wh_id = cfg.create_target("WH", kind="webhook", config=CONFIGS["webhook"], enabled=True)

        now = [AT]
        probe_results = [
            SendResult(status="transient_error", code="http_connect"),
            SendResult(status="success", code="telegram_accepted"),
        ]
        probe_calls = []

        def handle(request):
            probe_calls.append(str(request.url))
            res = probe_results.pop(0)
            if res.status == "transient_error":
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(200, json={"ok": True, "result": {"id": 1}})

        async def scenario():
            registry = NotifierRegistry(app.state.vault, http_transport=httpx.MockTransport(handle))
            worker = DeliveryWorker(app.state.engine, registry.notifiers, clock=lambda: now[0])
            try:
                # 1. Healthy targets: 0 probes.
                assert await worker.probe_idle_once() is None
                assert probe_calls == []

                # 2. Faulty webhook (no probe) and retrying telegram (queue open): 0 probes.
                _seed_failed_delivery(app.state.engine, wh_id, at=AT - 200, status_value="failed")
                ev_retry, _ = _seed_failed_delivery(
                    app.state.engine, tg_id, at=AT - 200, status_value="retry"
                )
                assert await worker.probe_idle_once() is None
                assert probe_calls == []

                # 3. Mark telegram outbox failed (queue empty) at AT - 10; first probe due at +60s.
                with write_session(app.state.engine) as session:
                    ev = session.get(Outbox, ev_retry)
                    ev.status = "failed"
                    ev.completed_at = AT - 10
                    session.scalar(
                        select(DeliveryAttempt).where(DeliveryAttempt.event_id == ev_retry)
                    ).finished_at = AT - 10

                now[0] = AT + IDLE_PROBE_DELAYS[0] - 11
                assert await worker.probe_idle_once() is None
                assert probe_calls == []

                # First probe runs at anchor + 60s, fails transiently -> backs off 120s.
                now[0] = AT - 10 + IDLE_PROBE_DELAYS[0]
                assert await worker.probe_idle_once() == tg_id
                assert len(probe_calls) == 1
                assert probe_calls[0].endswith("/getMe")
                with Session(app.state.engine) as session:
                    assert session.get(SystemState, "delivery:" + tg_id).fault is True

                # Before 120s backoff expires: no probe.
                now[0] += IDLE_PROBE_DELAYS[1] - 1
                assert await worker.probe_idle_once() is None
                assert len(probe_calls) == 1

                # At backoff expiry: second probe succeeds -> fault cleared!
                now[0] += 1
                assert await worker.probe_idle_once() == tg_id
                assert len(probe_calls) == 2
                with Session(app.state.engine) as session:
                    assert session.get(SystemState, "delivery:" + tg_id).fault is False

                # Subsequent tick: 0 probes.
                now[0] += 1000
                assert await worker.probe_idle_once() is None
                assert len(probe_calls) == 2
            finally:
                await registry.aclose()

        asyncio.run(scenario())


def test_idle_probe_stops_on_permanent_probe_error_without_mutating_fault_code(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        cfg = Configuration(app.state.engine, app.state.vault)
        bark_id = cfg.create_target("Bark", kind="bark", config=CONFIGS["bark"], enabled=True)
        _seed_failed_delivery(app.state.engine, bark_id, at=AT - 200, code="http_connect")

        now = [AT]
        calls = []

        def handle(request):
            calls.append(request.url.path)
            return httpx.Response(404)

        async def scenario():
            registry = NotifierRegistry(app.state.vault, http_transport=httpx.MockTransport(handle))
            worker = DeliveryWorker(app.state.engine, registry.notifiers, clock=lambda: now[0])
            try:
                assert await worker.probe_idle_once() == bark_id
                assert len(calls) == 1
                # Must not mutate original http_connect code and must not keep hammering /ping.
                with Session(app.state.engine) as session:
                    state = session.get(SystemState, "delivery:" + bark_id)
                    assert state.fault is True and state.code == "http_connect"
                now[0] += 10_000
                assert await worker.probe_idle_once() is None
                assert len(calls) == 1
            finally:
                await registry.aclose()

        asyncio.run(scenario())


def test_idle_probe_never_runs_for_permanent_or_unknown_faults(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        cfg = Configuration(app.state.engine, app.state.vault)
        tg1 = cfg.create_target("TG1", kind="telegram", config=CONFIGS["telegram"], enabled=True)
        tg2 = cfg.create_target("TG2", kind="telegram", config=CONFIGS["telegram"], enabled=True)
        _seed_failed_delivery(app.state.engine, tg1, at=AT - 500, code="telegram_rejected")
        _seed_failed_delivery(app.state.engine, tg2, at=AT - 500, code="http_result_unknown")

        stub = _ProbeStub(SendResult(status="success", code="telegram_accepted"))
        worker = DeliveryWorker(app.state.engine, {"telegram": stub}, clock=lambda: AT)
        assert asyncio.run(worker.probe_idle_once()) is None
        assert stub.probe_calls == 0


def test_target_fault_reset_endpoint_archives_without_fake_recovery_alert(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        cfg = Configuration(app.state.engine, app.state.vault)
        tg_id = cfg.create_target(
            "SeekBell_TG", kind="telegram", config=CONFIGS["telegram"], enabled=True
        )
        alert_id = cfg.create_target(
            "AlertWH", kind="webhook", config=CONFIGS["webhook"], enabled=True
        )
        settings = get_settings(app.state.engine)
        update_settings(app.state.engine, True, [alert_id], settings["revision"], delay_seconds=300)

        now_ts = time.time()
        _, fault_id = _seed_failed_delivery(
            app.state.engine, tg_id, at=now_ts - 100, code="http_connect"
        )

        # Empty-queue transient fault guide steps must not say "等待自动重试".
        detail = problem_detail(app.state.engine, fault_id, [], at=now_ts)
        assert detail["handling"] == "verifying"
        assert "等待自动重试" not in detail["guide"]["steps"]
        assert "探活" in (detail["hint"] or "")

        # Reset via API archives fault, cancels pending fault alerts, does NOT queue recovery alert.
        assert client.post("/api/manage/operations/targets/missing/reset").status_code == 404
        res = client.post(f"/api/manage/operations/targets/{tg_id}/reset")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True and body["fault_archived"] is True

        # Second call is idempotent.
        res2 = client.post(f"/api/manage/operations/targets/{tg_id}/reset")
        assert res2.status_code == 200 and res2.json()["fault_archived"] is False

        with Session(app.state.engine) as session:
            state = session.get(SystemState, "delivery:" + tg_id)
            assert state.fault is False
            phases = session.scalars(
                select(SystemEvent.phase).where(SystemEvent.component == "delivery:" + tg_id)
            ).all()
            assert "closed" in phases and "recovery" not in phases
            deliveries = session.scalars(select(AlertDelivery)).all()
            assert len(deliveries) == 1 and deliveries[0].result == "cancelled"

        after = body["reset_at"] + 1
        fresh_observed = running(
            started_at=after - 100,
            actors={
                name: {"alive": True, "last_loop_at": after - 1}
                for name in ("collection", "delivery", "retention", "alerts")
            },
        )
        snap = status(app.state.engine, fresh_observed, QUIET_HOTLISTS, at=after)
        assert snap["problems"] == []
        row = next(item for item in snap["targets"] if item["id"] == tg_id)
        assert row["fault"] is False and row["recovered_at"] is None and row["reset_at"] is not None

        hist = problem_history(app.state.engine, at=after)["items"]
        assert hist[0]["status"] == "archived"
        assert hist[0]["close_reason"] == "manual_reset"
        assert hist[0]["close_reason_label"] == "手动重置状态"


def test_alert_worker_success_also_recovers_target_fault(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        cfg = Configuration(app.state.engine, app.state.vault)
        wh_id = cfg.create_target("WH", kind="webhook", config=CONFIGS["webhook"], enabled=True)
        settings = get_settings(app.state.engine)
        update_settings(app.state.engine, True, [wh_id], settings["revision"], delay_seconds=0)

        _seed_failed_delivery(app.state.engine, wh_id, at=AT - 50, code="http_connect")
        # AlertDelivery for that fault is pending; delivering it succeeds on WH -> WH fault clears.
        stub = _ProbeStub(SendResult(status="success", code="webhook_accepted"))
        worker = AlertWorker(app.state.engine, {"webhook": stub}, clock=lambda: AT)
        assert asyncio.run(worker.run_once()) is not None
        with Session(app.state.engine) as session:
            assert session.get(SystemState, "delivery:" + wh_id).fault is False
