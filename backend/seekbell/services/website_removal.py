"""Two-mode website removal: config-only (Option A) or transactional site data purge (Option B)."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from seekbell.collectors.base import ENGINE_HTTPX
from seekbell.db.models import (
    AlertDelivery,
    DeliveredPost,
    DeliveryAttempt,
    HotlistProbe,
    HotlistRuntimeState,
    HotlistSnapshot,
    ManualDelivery,
    Outbox,
    OutboxContribution,
    Post,
    RuleHit,
    SeenPost,
    Source,
    SourceItem,
    SourceProbe,
    SourceRun,
    SourceRunMetric,
    SourceState,
    SystemEvent,
    SystemState,
    Task,
    TaskEvaluation,
    TaskVersion,
    Website,
    WebsiteEngineSettings,
    WebsiteInstallation,
)
from seekbell.db.transactions import write_session
from seekbell.services.request_budget import clear_engine_backoff, request_state_detail
from seekbell.services.runtime_state import (
    get_hotlist_runtime_state,
    reset_hotlist_cycle,
    reset_source_cycle,
)
from seekbell.services.task_websites import applies_to
from seekbell.sites.hotlists import HOTLIST_SOURCES


class WebsiteRemovalConflict(Exception):
    pass


def _linked_tasks(session: Session, website_id: str) -> list[dict]:
    rows = session.execute(
        select(Task, TaskVersion)
        .join(
            TaskVersion,
            (TaskVersion.task_id == Task.id) & (TaskVersion.version == Task.current_version),
        )
        .where(applies_to(website_id), Task.deleted_at.is_(None))
        .order_by(Task.id)
    ).all()
    return [
        {"id": task.id, "name": version.name, "enabled": task.enabled} for task, version in rows
    ]


def _manual_delivery_ids(session: Session, website_id: str, outbox_ids: set[str]) -> list[str]:
    matched: list[str] = []
    for row in session.scalars(select(ManualDelivery)):
        if row.source_event_id in outbox_ids:
            matched.append(row.id)
            continue
        payload = row.payload if isinstance(row.payload, dict) else {}
        post = payload.get("post") if isinstance(payload.get("post"), dict) else {}
        if payload.get("website_id") == website_id or post.get("website_id") == website_id:
            matched.append(row.id)
    return matched


def _active_leased_count(session: Session, website_id: str, now: float) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(Outbox)
            .where(
                Outbox.website_id == website_id,
                Outbox.status == "leased",
                Outbox.lease_until > now,
            )
        )
        or 0
    )


def _site_counts(session: Session, website_id: str, source_id: str) -> dict[str, int]:
    source_component = "source:" + source_id
    outbox_ids = set(session.scalars(select(Outbox.id).where(Outbox.website_id == website_id)))
    manual_ids = _manual_delivery_ids(session, website_id, outbox_ids)
    posts = int(
        session.scalar(select(func.count()).select_from(Post).where(Post.website_id == website_id))
        or 0
    )
    source_items = int(
        session.scalar(
            select(func.count())
            .select_from(SourceItem)
            .where(or_(SourceItem.website_id == website_id, SourceItem.source_id == source_id))
        )
        or 0
    )
    rule_hits = int(
        session.scalar(
            select(func.count()).select_from(RuleHit).where(RuleHit.website_id == website_id)
        )
        or 0
    )
    task_evaluations = int(
        session.scalar(
            select(func.count())
            .select_from(TaskEvaluation)
            .where(TaskEvaluation.website_id == website_id)
        )
        or 0
    )
    outbox_count = len(outbox_ids)
    pending_outbox = int(
        session.scalar(
            select(func.count())
            .select_from(Outbox)
            .where(
                Outbox.website_id == website_id,
                Outbox.status.in_(("pending", "retry", "leased")),
            )
        )
        or 0
    )
    delivered_posts = int(
        session.scalar(
            select(func.count())
            .select_from(DeliveredPost)
            .where(DeliveredPost.website_id == website_id)
        )
        or 0
    )
    manual_deliveries = len(manual_ids)
    source_runs = int(
        session.scalar(
            select(func.count()).select_from(SourceRun).where(SourceRun.source_id == source_id)
        )
        or 0
    )
    source_probes = int(
        session.scalar(
            select(func.count()).select_from(SourceProbe).where(SourceProbe.source_id == source_id)
        )
        or 0
    )
    hotlist_probes = int(
        session.scalar(
            select(func.count())
            .select_from(HotlistProbe)
            .where(HotlistProbe.website_id == website_id)
        )
        or 0
    )
    system_events = int(
        session.scalar(
            select(func.count())
            .select_from(SystemEvent)
            .where(SystemEvent.component == source_component)
        )
        or 0
    )
    hotlist_snapshots = int(
        session.scalar(
            select(func.count())
            .select_from(HotlistSnapshot)
            .where(HotlistSnapshot.website_id == website_id)
        )
        or 0
    )
    seen_posts = int(
        session.scalar(
            select(func.count()).select_from(SeenPost).where(SeenPost.website_id == website_id)
        )
        or 0
    )
    return {
        "posts": posts,
        "source_items": source_items,
        "rule_hits": rule_hits,
        "task_evaluations": task_evaluations,
        "outbox": outbox_count,
        "pending_outbox": pending_outbox,
        "delivered_posts": delivered_posts,
        "manual_deliveries": manual_deliveries,
        "source_runs": source_runs,
        "probes": source_probes + hotlist_probes,
        "system_events": system_events,
        "hotlist_snapshots": hotlist_snapshots,
        "seen_posts": seen_posts,
    }


def _confirmation_token(
    website_id: str,
    state_generation: int,
    hotlist_generation: int,
    linked_tasks: list[dict],
) -> str:
    payload = {
        "website_id": website_id,
        "source_generation": state_generation,
        "hotlist_generation": hotlist_generation,
        "linked_tasks": [item["id"] for item in linked_tasks],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def remove_preview(engine, website_id: str, *, at: float) -> dict:
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        if session.get(WebsiteInstallation, website_id) is None:
            raise WebsiteRemovalConflict("请先添加该内置网站。")
        website = session.get(Website, website_id)
        source = session.scalar(select(Source).where(Source.website_id == website_id))
        state = session.get(SourceState, source.id)
        rt = session.get(HotlistRuntimeState, website_id)
        hl_gen = int(rt.state_generation or 1) if rt is not None else 1
        linked = _linked_tasks(session, website_id)
        leased = _active_leased_count(session, website_id, at)
        counts = _site_counts(session, website_id, source.id)
        wait = request_state_detail(session, website_id, at)
        return {
            "website_id": website_id,
            "name": website.name,
            "linked_tasks": linked,
            "can_remove": len(linked) == 0,
            "active_leased_deliveries": leased,
            "can_delete_data": len(linked) == 0 and leased == 0,
            "counts": counts,
            "total_records": sum(
                counts[k]
                for k in (
                    "posts",
                    "rule_hits",
                    "outbox",
                    "manual_deliveries",
                    "source_runs",
                    "probes",
                    "system_events",
                    "hotlist_snapshots",
                    "seen_posts",
                )
            ),
            "site_cooldown_preserved": bool(wait["site_limit_until"] > at),
            "site_cooldown_until": wait["site_limit_until"] or None,
            "confirmation": _confirmation_token(
                website_id, int(state.state_generation or 1), hl_gen, linked
            ),
        }


def remove_website_data(
    engine,
    website_id: str,
    *,
    delete_data: bool = False,
    confirmation: str | None = None,
    at: float,
) -> dict:
    """Atomically execute Option A (config-only) or Option B (full site business data purge)."""
    with write_session(engine) as session:
        installation = session.get(WebsiteInstallation, website_id)
        if installation is None:
            raise WebsiteRemovalConflict("请先添加该内置网站。")
        linked = _linked_tasks(session, website_id)
        if linked:
            raise WebsiteRemovalConflict("请先处理该网站关联的任务。")
        website = session.get(Website, website_id)
        source = session.scalar(select(Source).where(Source.website_id == website_id))
        state = session.get(SourceState, source.id)
        rt = get_hotlist_runtime_state(session, website_id)
        src_gen = int(state.state_generation or 1)
        hl_gen = int(rt.state_generation or 1)

        if not delete_data:
            website.enabled = False
            source.enabled = False
            reset_source_cycle(
                session,
                website_id,
                reason="website_removed",
                at=at,
                mark_baseline=True,
            )
            new_hl_gen = hl_gen
            if website_id in HOTLIST_SOURCES:
                hl_res = reset_hotlist_cycle(session, website_id, reason="website_removed", at=at)
                new_hl_gen = hl_res["state_generation"]
            eng = session.get(WebsiteEngineSettings, website_id)
            if eng is not None:
                eng.rss_engine_id = ENGINE_HTTPX
                eng.hotlist_engine_id = ENGINE_HTTPX
            session.delete(installation)
            session.flush()
            return {
                "ok": True,
                "mode": "keep_data",
                "website_id": website_id,
                "hotlist_generation": new_hl_gen,
                "deleted": {},
            }

        expected_token = _confirmation_token(website_id, src_gen, hl_gen, linked)
        if not confirmation or confirmation != expected_token:
            raise WebsiteRemovalConflict("删除确认信息无效或网站状态已变更，请重新确认后再删除。")
        if _active_leased_count(session, website_id, at) > 0:
            raise WebsiteRemovalConflict(
                "该网站当前有正在发送中的通知，请等待发送完成后再执行完整删除。"
            )

        website.enabled = False
        source.enabled = False
        source_component = "source:" + source.id

        outbox_ids = list(session.scalars(select(Outbox.id).where(Outbox.website_id == website_id)))
        outbox_id_set = set(outbox_ids)
        manual_ids = _manual_delivery_ids(session, website_id, outbox_id_set)
        sys_event_ids = list(
            session.scalars(select(SystemEvent.id).where(SystemEvent.component == source_component))
        )
        hit_ids = list(session.scalars(select(RuleHit.id).where(RuleHit.website_id == website_id)))
        run_ids = list(
            session.scalars(select(SourceRun.id).where(SourceRun.source_id == source.id))
        )

        def _del(model, *conds) -> int:
            return int(
                session.execute(
                    delete(model).where(*conds).execution_options(synchronize_session=False)
                ).rowcount
                or 0
            )

        deleted: dict[str, int] = {}
        # 1. System faults & alert deliveries for this source only.
        deleted["alert_deliveries"] = (
            _del(AlertDelivery, AlertDelivery.event_id.in_(sys_event_ids)) if sys_event_ids else 0
        )
        deleted["system_events"] = _del(SystemEvent, SystemEvent.component == source_component)
        deleted["system_states"] = _del(SystemState, SystemState.component == source_component)

        # 2. Manual deliveries & automatic delivery queue/attempts/contributions for this website.
        deleted["manual_deliveries"] = (
            _del(ManualDelivery, ManualDelivery.id.in_(manual_ids)) if manual_ids else 0
        )
        deleted["delivery_attempts"] = (
            _del(DeliveryAttempt, DeliveryAttempt.event_id.in_(outbox_ids)) if outbox_ids else 0
        )
        contrib_conds = []
        if outbox_ids:
            contrib_conds.append(OutboxContribution.event_id.in_(outbox_ids))
        if hit_ids:
            contrib_conds.append(OutboxContribution.hit_id.in_(hit_ids))
        deleted["outbox_contributions"] = (
            _del(OutboxContribution, or_(*contrib_conds)) if contrib_conds else 0
        )
        deleted["outbox"] = _del(Outbox, Outbox.website_id == website_id)
        deleted["delivered_posts"] = _del(DeliveredPost, DeliveredPost.website_id == website_id)

        # 3. Rule hits, task evaluations, posts, source items, and identity ledger for this website.
        deleted["rule_hits"] = _del(RuleHit, RuleHit.website_id == website_id)
        deleted["task_evaluations"] = _del(TaskEvaluation, TaskEvaluation.website_id == website_id)
        deleted["posts"] = _del(Post, Post.website_id == website_id)
        deleted["source_items"] = _del(
            SourceItem,
            or_(SourceItem.website_id == website_id, SourceItem.source_id == source.id),
        )
        deleted["seen_posts"] = _del(SeenPost, SeenPost.website_id == website_id)

        # 4. Runs, diagnostics, probes, and hotlist snapshots for this website.
        deleted["source_run_metrics"] = (
            _del(SourceRunMetric, SourceRunMetric.run_id.in_(run_ids)) if run_ids else 0
        )
        deleted["source_runs"] = _del(SourceRun, SourceRun.source_id == source.id)
        deleted["source_probes"] = _del(SourceProbe, SourceProbe.source_id == source.id)
        deleted["hotlist_probes"] = _del(HotlistProbe, HotlistProbe.website_id == website_id)
        deleted["hotlist_snapshots"] = _del(
            HotlistSnapshot, HotlistSnapshot.website_id == website_id
        )

        # 5. Reset SourceState & HotlistRuntimeState to clean fresh-baseline state with bumped
        #    generations; preserve WebsiteRequestState origin limits (clear only engine backoff).
        state.initialized = False
        state.needs_baseline = True
        state.last_attempt_at = None
        state.last_success_at = None
        state.last_error_code = None
        state.failures = 0
        state.next_attempt_at = 0
        state.previous_window = []
        state.window_count = 0
        state.possible_gap = False
        state.last_gap_at = None
        state.state_generation = src_gen + 1
        state.state_reset_at = at
        state.state_reset_reason = "website_removed"

        rt.state_generation = hl_gen + 1
        rt.state_reset_at = at
        rt.state_reset_reason = "website_removed"

        eng = session.get(WebsiteEngineSettings, website_id)
        if eng is not None:
            eng.rss_engine_id = ENGINE_HTTPX
            eng.hotlist_engine_id = ENGINE_HTTPX

        clear_engine_backoff(session, website_id, now=at)
        session.delete(installation)
        session.flush()
        return {
            "ok": True,
            "mode": "delete_data",
            "website_id": website_id,
            "hotlist_generation": rt.state_generation,
            "deleted": deleted,
        }
