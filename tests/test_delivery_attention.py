"""Tests for 7-day unacknowledged delivery attention inbox and acknowledgement APIs."""

import time
from uuid import uuid4

from fastapi.testclient import TestClient
from seekbell.config import Settings
from seekbell.db.models import NotificationTarget, Outbox, SeenPost
from seekbell.db.transactions import write_session
from seekbell.main import create_app
from seekbell.services.configuration import Configuration
from seekbell.services.history import ATTENTION_WINDOW_SECONDS, History
from seekbell.services.overview import overview
from sqlalchemy.orm import Session

from tests.notifier_helpers import CONFIGS
from tests.runtime_helpers import PassiveRuntime
from tests.test_management import authenticate


def _seed_outbox(
    engine,
    target_id,
    *,
    post_id,
    status,
    created_at,
    completed_at=None,
    uncertain=False,
    acknowledged_at=None,
):
    event_id = "ev-" + str(uuid4())[:8]
    with write_session(engine) as session:
        target = session.get(NotificationTarget, target_id)
        if session.get(SeenPost, ("nodeseek", post_id)) is None:
            session.add(
                SeenPost(website_id="nodeseek", external_post_id=post_id, first_seen_at=created_at)
            )
            session.flush()
        session.add(
            Outbox(
                id=event_id,
                website_id="nodeseek",
                external_post_id=post_id,
                target_id=target_id,
                target_snapshot={
                    "id": target.id,
                    "name": target.name,
                    "kind": target.kind,
                    "revision": target.revision,
                },
                payload={
                    "schema_version": 1,
                    "event_id": event_id,
                    "post": {
                        "website_id": "nodeseek",
                        "external_post_id": post_id,
                        "title": f"帖子 {post_id}",
                        "url": f"https://www.nodeseek.com/post-{post_id}-1",
                    },
                    "matched_tasks": [],
                },
                status=status,
                uncertain=uncertain,
                attempt_count=1,
                available_at=created_at + 60,
                created_at=created_at,
                completed_at=completed_at,
                acknowledged_at=acknowledged_at,
                last_result="transient_error" if status in ("failed", "retry") else "success",
                last_error_code="http_connect" if status in ("failed", "retry") else None,
            )
        )
    return event_id


def test_attention_count_rules_7day_expiry_and_acknowledge_endpoints(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), runtime_factory=PassiveRuntime)
    with TestClient(app) as client:
        authenticate(client)
        cfg = Configuration(app.state.engine, app.state.vault)
        target_id = cfg.create_target(
            "TG", kind="telegram", config=CONFIGS["telegram"], enabled=True
        )
        now = time.time()

        # 1. Recent failed (unacked) -> counts.
        ev_recent_fail_1 = _seed_outbox(
            app.state.engine,
            target_id,
            post_id="101",
            status="failed",
            created_at=now - 3600,
            completed_at=now - 3500,
        )
        ev_recent_fail_2 = _seed_outbox(
            app.state.engine,
            target_id,
            post_id="102",
            status="failed",
            created_at=now - 1800,
            completed_at=now - 1700,
            uncertain=True,
        )
        # 2. Active retry -> counts.
        ev_retry = _seed_outbox(
            app.state.engine,
            target_id,
            post_id="103",
            status="retry",
            created_at=now - 600,
        )
        # 3. Sent even with uncertain=True -> does NOT count as attention.
        _seed_outbox(
            app.state.engine,
            target_id,
            post_id="104",
            status="sent",
            created_at=now - 500,
            completed_at=now - 490,
            uncertain=True,
        )
        # 4. Cancelled with uncertain=True -> does NOT count.
        _seed_outbox(
            app.state.engine,
            target_id,
            post_id="105",
            status="cancelled",
            created_at=now - 500,
            completed_at=now - 490,
            uncertain=True,
        )
        # 5. Failed older than 7 days -> auto-expires from attention!
        _seed_outbox(
            app.state.engine,
            target_id,
            post_id="106",
            status="failed",
            created_at=now - ATTENTION_WINDOW_SECONDS - 120,
            completed_at=now - ATTENTION_WINDOW_SECONDS - 60,
        )
        # 6. Recent failed already acknowledged -> does NOT count.
        _seed_outbox(
            app.state.engine,
            target_id,
            post_id="107",
            status="failed",
            created_at=now - 1000,
            completed_at=now - 900,
            acknowledged_at=now - 800,
        )

        # Overview reports 3 attention items (2 unacked recent failed + 1 retry).
        snap = overview(app.state.engine, "24h", at=now)
        assert snap["current"]["attention"] == 3
        # Historical uncertain audit count is still tracked separately.
        assert snap["current"]["uncertain"] == 3

        # Listing with status=attention returns the exact 3 rows and original_url on each.
        listing = client.get(
            "/api/manage/history/deliveries", params={"status": "attention"}
        ).json()
        assert listing["total"] == 3
        assert listing["unacknowledged_failed"] == 2
        ids = {row["id"] for row in listing["items"]}
        assert ids == {ev_recent_fail_1, ev_recent_fail_2, ev_retry}
        assert all(row["needs_attention"] is True for row in listing["items"])
        assert all(
            row["original_url"].startswith("https://www.nodeseek.com/post-")
            for row in listing["items"]
        )

        # Counts API no longer includes "manual".
        counts = client.get("/api/manage/history/counts").json()
        assert set(counts) == {"deliveries", "tests"}

        # Single acknowledge clears ev_recent_fail_1 without altering status or deleting it.
        assert client.post("/api/manage/history/deliveries/missing/acknowledge").status_code == 404
        ack1 = client.post(f"/api/manage/history/deliveries/{ev_recent_fail_1}/acknowledge")
        assert ack1.status_code == 200
        assert ack1.json()["acknowledged"] is True
        # Idempotent second call.
        ack1_again = client.post(f"/api/manage/history/deliveries/{ev_recent_fail_1}/acknowledge")
        assert ack1_again.status_code == 200 and ack1_again.json()["acknowledged"] is False

        with Session(app.state.engine) as session:
            row = session.get(Outbox, ev_recent_fail_1)
            assert row.status == "failed" and row.acknowledged_at is not None

        assert overview(app.state.engine, "24h", at=time.time())["current"]["attention"] == 2

        # Acknowledge-all clears remaining unacked failed (ev_recent_fail_2), leaving retry intact.
        ack_all = client.post("/api/manage/history/deliveries/acknowledge-all")
        assert ack_all.status_code == 200
        assert ack_all.json()["acknowledged"] == 1

        final_listing = client.get(
            "/api/manage/history/deliveries", params={"status": "attention"}
        ).json()
        assert final_listing["total"] == 1
        assert final_listing["unacknowledged_failed"] == 0
        assert final_listing["items"][0]["id"] == ev_retry
        assert overview(app.state.engine, "24h", at=time.time())["current"]["attention"] == 1

        # All historical failed records are still queryable under status=failed.
        failed_all = History(app.state.engine).list_deliveries(status="failed", at=time.time())
        assert failed_all["total"] == 4
