"""Read-only facts for the operations center: no network access and no writes."""

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from seekbell.collectors.base import (
    ENGINE_CONFIG_BLOCKED_CODES,
    ENGINE_HTTPX,
    ENGINE_LABELS,
)
from seekbell.collectors.manager import snapshot_engine
from seekbell.db.models import (
    AlertDelivery,
    AlertSettings,
    DeliveryAttempt,
    HotlistRuntimeState,
    HotlistSnapshot,
    NotificationTarget,
    Outbox,
    Source,
    SourceProbe,
    SourceRun,
    SourceRunMetric,
    SourceState,
    SystemEvent,
    SystemState,
    TargetTestAttempt,
    Website,
    WebsiteInstallation,
)
from seekbell.services.alerts import (
    CLOSE_REASON_LABELS,
    close_fault,
    next_round_seconds,
    object_active,
)
from seekbell.services.backup_schedule import COMPONENT as BACKUP_COMPONENT
from seekbell.services.collectors import resolve_hotlist_engine, website_engine_settings
from seekbell.services.delivery import NON_PROBEABLE_CODES, PROBEABLE_KINDS
from seekbell.services.disk import COMPONENT as DISK_COMPONENT
from seekbell.services.fault_guide import (
    ACTION,
    AUTO,
    guide_for,
    guide_view,
    runtime_guide,
    source_guide,
)
from seekbell.services.history import read_session
from seekbell.services.hotlist_settings import configuration
from seekbell.services.overview_preferences import hotlist_catalog
from seekbell.services.request_budget import WAIT_REASON_LABELS, request_state_detail
from seekbell.services.source_probe import next_source_attempt, probe_backoff
from seekbell.services.stalls import PREFIX as STALL_PREFIX
from seekbell.services.stalls import stalled
from seekbell.sites.hotlists import HOTLIST_SOURCES

VERIFYING = "verifying"
GAP_WINDOW_SECONDS = 7 * 86400
SHORT_PROBLEM_SECONDS = 60
PROBLEM_KINDS = ("source", "delivery", "runtime")
SERVICES = {
    "collection": "采集",
    "delivery": "投递",
    "retention": "历史清理",
    "alerts": "系统告警",
}
SEVERITY = {"none": 0, "ok": 0, "wait": 1, "warn": 2, "fail": 3}
STATUS_ORDER = {ACTION: 0, AUTO: 1, VERIFYING: 2}
OPEN_OUTBOX = ("pending", "retry")
UNCERTAIN_OUTBOX = ("pending", "retry", "leased", "failed")
RESULT_LABELS = {
    "success": ("ok", "成功"),
    "transient_error": ("warn", "暂时失败"),
    "permanent_error": ("fail", "失败"),
    "unknown": ("warn", "结果不确定"),
    "in_progress": ("wait", "发送中"),
}


class MissingProblem(LookupError):
    pass


def node(state, tone, label, detail=None, at=None):
    return {"state": state, "tone": tone, "label": label, "detail": detail, "at": at}


DASH = node("none", "none", "—")
NO_RECORD = node("no_record", "none", "尚无记录")
NO_INPUT = node("no_input", "none", "无新输入")


def _schedule_node(
    session, website_id, source, state, enabled, active, at, engine_snap=None, wait_detail=None
):
    if not enabled:
        return node("paused", "none", "已暂停")
    if not active:
        return node("stopped", "fail", "后台已停止")
    if engine_snap is not None and not engine_snap.available:
        return node("blocked", "fail", "采集引擎不可用", engine_snap.blocked_code)
    wait = wait_detail if wait_detail is not None else request_state_detail(session, website_id, at)
    if wait["until"] > at and wait["reason"] in (
        "server_retry_after",
        "rate_limit",
        "site_cooldown",
        "engine_backoff",
    ):
        return node(
            "limited",
            "wait",
            WAIT_REASON_LABELS.get(wait["reason"], "来源受限"),
            "解除于",
            wait["until"],
        )
    if state.last_attempt_at is None:
        return node("first", "wait", "待首次采集")
    probed = probe_backoff(session.get(SourceProbe, source.id))
    if probed > at:
        return node("limited", "wait", "测试后退避", "解除于", probed)
    if state.state_reset_at is not None and state.last_attempt_at < state.state_reset_at:
        return node("verifying", "wait", "待验证")
    return node("scheduled", "ok", "正常")


def _parse_detail(run):
    if run is None:
        return None
    issues = len(run.diagnostics or [])
    return f"{run.raw_count} 条" + (f"，异常 {issues} 项" if issues else "")


def _round_node(run):
    if run is None or run.status != "success":
        return NO_RECORD
    if run.code == "baseline":
        return node("baseline", "ok", "完成", "基线轮，不发送")
    if not run.new_posts:
        return node("done", "ok", "完成", "本轮无新帖")
    parts = [f"新帖 {run.new_posts}", f"命中 {run.hit_count}", f"入队 {run.queued_count}"]
    if run.insufficient_count:
        parts.append(f"信息不足 {run.insufficient_count}")
    return node("done", "ok", "完成", " · ".join(parts))


def _source_nodes(state, run, enabled, active, engine_snap=None, *, pending_verify=False):
    if not enabled or not active:
        return DASH, DASH, DASH
    if engine_snap is not None and not engine_snap.available:
        return (
            node("failed", "fail", "不可用", engine_snap.blocked_code),
            NO_INPUT,
            NO_INPUT,
        )
    if pending_verify:
        return node("verifying", "wait", "待验证"), NO_RECORD, NO_RECORD
    if state.last_attempt_at is None:
        return NO_RECORD, NO_RECORD, NO_RECORD
    if state.failures == 0 and state.last_error_code in ENGINE_CONFIG_BLOCKED_CODES:
        return node("wait", "wait", "待恢复", None, state.last_success_at), NO_INPUT, NO_INPUT
    code = state.last_error_code if state.failures else None
    fetched = node("ok", "ok", "正常", None, state.last_success_at)
    if code is None:
        return fetched, node("ok", "ok", "正常", _parse_detail(run)), _round_node(run)
    failed = node("failed", "fail", "失败", code)
    if source_guide(code).stage == "parse":
        return fetched, failed, NO_INPUT
    return failed, NO_INPUT, NO_INPUT


def _run_summary(run, metric):
    if run is None:
        return None
    last_engine = metric.engine_id if metric is not None else ENGINE_HTTPX
    return {
        "engine_id": last_engine,
        "engine_label": ENGINE_LABELS.get(last_engine, last_engine),
        "status": run.status,
        "code": run.code,
        "http_status": metric.http_status if metric is not None else None,
        "duration_ms": metric.duration_ms if metric is not None else None,
        "connect_ms": metric.connect_ms if metric is not None else None,
        "page_ms": metric.page_ms if metric is not None else None,
        "item_count": run.raw_count if run.status == "success" else None,
        "at": run.at,
        "state_generation": metric.state_generation if metric is not None else None,
    }


def _sources(session, active, at):
    rows = []
    for website, source, state in session.execute(
        select(Website, Source, SourceState)
        .join(WebsiteInstallation, WebsiteInstallation.website_id == Website.id)
        .join(Source, Source.website_id == Website.id)
        .join(SourceState, SourceState.source_id == Source.id)
        .order_by(WebsiteInstallation.position, Website.id, Source.id)
    ):
        enabled = website.enabled and source.enabled
        rss_engine_id, _ = website_engine_settings(session, website.id)
        engine_snap = snapshot_engine(session, rss_engine_id)
        current_gen = int(state.state_generation or 1)
        latest_run = session.scalars(
            select(SourceRun)
            .where(SourceRun.source_id == source.id)
            .order_by(SourceRun.id.desc())
            .limit(1)
        ).first()
        latest_metric = (
            session.get(SourceRunMetric, latest_run.id) if latest_run is not None else None
        )
        run_in_current_cycle = False
        if latest_run is not None:
            if state.state_reset_at is None:
                run_in_current_cycle = True
            elif latest_metric is not None and latest_metric.state_generation is not None:
                run_in_current_cycle = latest_metric.state_generation == current_gen
            else:
                run_in_current_cycle = latest_run.at >= state.state_reset_at

        current_run = latest_run if run_in_current_cycle else None
        current_metric = latest_metric if run_in_current_cycle else None
        previous_run = None if run_in_current_cycle else latest_run
        previous_metric = None if run_in_current_cycle else latest_metric

        pending_verify = bool(
            state.state_reset_at is not None
            and current_run is None
            and state.failures == 0
            and state.last_error_code is None
        )
        wait_detail = request_state_detail(session, website.id, at)
        fetch, parse, latest = _source_nodes(
            state,
            current_run,
            enabled,
            active,
            engine_snap,
            pending_verify=pending_verify,
        )
        gap = state.last_gap_at
        rows.append(
            {
                "website_id": website.id,
                "source_id": source.id,
                "name": website.name,
                "enabled": enabled,
                "engine_id": rss_engine_id,
                "engine_label": ENGINE_LABELS.get(rss_engine_id, rss_engine_id),
                "engine_status": engine_snap.blocked_code or "ok",
                "state_generation": current_gen,
                "state_reset_at": state.state_reset_at,
                "state_reset_reason": state.state_reset_reason,
                "failures": int(state.failures or 0),
                "pending_verify": pending_verify and enabled and active and engine_snap.available,
                "wait": {
                    "reason": wait_detail["reason"],
                    "label": WAIT_REASON_LABELS.get(wait_detail["reason"]),
                    "code": wait_detail["code"],
                    "until": wait_detail["until"] if wait_detail["until"] > at else None,
                    "site_limit_until": wait_detail["site_limit_until"] or None,
                    "site_limit_reason": wait_detail["site_limit_reason"],
                    "site_limit_label": WAIT_REASON_LABELS.get(wait_detail["site_limit_reason"]),
                    "site_limit_code": wait_detail["site_limit_code"],
                },
                "schedule": _schedule_node(
                    session,
                    website.id,
                    source,
                    state,
                    enabled,
                    active,
                    at,
                    engine_snap,
                    wait_detail=wait_detail,
                ),
                "fetch": fetch,
                "parse": parse,
                "latest": latest,
                "last_success_at": state.last_success_at,
                "next_attempt_at": (
                    next_source_attempt(session, state, website.id, at)
                    if enabled and active and engine_snap.available
                    else None
                ),
                "gap_at": gap if gap is not None and at - gap <= GAP_WINDOW_SECONDS else None,
                "last_run": _run_summary(current_run, current_metric),
                "previous_run": _run_summary(previous_run, previous_metric),
            }
        )
    return rows


def _targets(session, at):
    queues, sending, expired = {}, {}, {}
    for target_id, status, count, earliest in session.execute(
        select(Outbox.target_id, Outbox.status, func.count(), func.min(Outbox.available_at))
        .where(Outbox.status.in_(OPEN_OUTBOX))
        .group_by(Outbox.target_id, Outbox.status)
    ):
        queue = queues.setdefault(target_id, {"pending": 0, "retry": 0, "earliest_at": None})
        queue[status] = count
        queue["earliest_at"] = min(
            value for value in (queue["earliest_at"], earliest) if value is not None
        )
    for target_id, lease_until in session.execute(
        select(Outbox.target_id, Outbox.lease_until).where(Outbox.status == "leased")
    ):
        bucket = sending if lease_until > at else expired
        bucket[target_id] = bucket.get(target_id, 0) + 1
    uncertain = dict(
        session.execute(
            select(Outbox.target_id, func.count())
            .where(Outbox.uncertain.is_(True), Outbox.status.in_(UNCERTAIN_OUTBOX))
            .group_by(Outbox.target_id)
        ).all()
    )
    newest = (
        select(func.max(DeliveryAttempt.id).label("id"))
        .join(Outbox, Outbox.id == DeliveryAttempt.event_id)
        .where(DeliveryAttempt.finished_at.is_not(None))
        .group_by(Outbox.target_id)
        .subquery()
    )
    latest = {
        target_id: attempt
        for target_id, attempt in session.execute(
            select(Outbox.target_id, DeliveryAttempt)
            .join(Outbox, Outbox.id == DeliveryAttempt.event_id)
            .join(newest, newest.c.id == DeliveryAttempt.id)
        )
    }
    faults = {
        state.component.partition(":")[2]: state
        for state in session.scalars(
            select(SystemState).where(
                SystemState.component.startswith("delivery:", autoescape=True)
            )
        )
    }
    rows = []
    for target in session.scalars(
        select(NotificationTarget)
        .where(NotificationTarget.deleted_at.is_(None), NotificationTarget.kind != "mock")
        .order_by(NotificationTarget.name, NotificationTarget.id)
    ):
        attempt = latest.get(target.id)
        state = faults.get(target.id)
        # If the channel fault was already recovered or manually reset after the last failed
        # automatic attempt, distinguish verified recovery from manual reset without faking either.
        recovered_at = None
        reset_at = None
        if (
            state is not None
            and not state.fault
            and attempt is not None
            and attempt.result != "success"
            and state.updated_at >= (attempt.finished_at or 0)
        ):
            terminal_phase = session.scalar(
                select(SystemEvent.phase)
                .where(
                    SystemEvent.component == state.component,
                    SystemEvent.generation == state.generation,
                    SystemEvent.phase.in_(("recovery", "closed")),
                )
                .order_by(SystemEvent.at.desc(), SystemEvent.id.desc())
                .limit(1)
            )
            if terminal_phase == "closed":
                reset_at = state.updated_at
            else:
                recovered_at = state.updated_at
        rows.append(
            {
                "id": target.id,
                "name": target.name,
                "kind": target.kind,
                "status": (
                    "unconfigured"
                    if not target.config_ciphertext
                    else "enabled"
                    if target.enabled
                    else "paused"
                ),
                "fault": bool(state and state.fault),
                "recovered_at": recovered_at,
                "reset_at": reset_at,
                "queue": queues.get(target.id, {"pending": 0, "retry": 0, "earliest_at": None}),
                "sending": sending.get(target.id, 0),
                "expired_leases": expired.get(target.id, 0),
                "uncertain": uncertain.get(target.id, 0),
                "last": (
                    {
                        "result": attempt.result,
                        "code": attempt.error_code,
                        "at": attempt.finished_at,
                    }
                    if attempt is not None
                    else None
                ),
            }
        )
    return rows


def _hotlist_node(
    period_id,
    memory,
    fetched,
    interval,
    viewing,
    source,
    at,
    *,
    engine_snap=None,
    pending_verify=False,
):
    if engine_snap is not None and not engine_snap.available:
        code = engine_snap.blocked_code or "engine_unavailable"
        if fetched is None:
            return node("failed", "fail", "引擎不可用，暂无数据", code)
        return node("stale", "warn", "引擎不可用，旧数据仍可看", code, fetched)
    if memory is None:
        if pending_verify:
            return node("verifying", "wait", "待验证", None, fetched)
        return node("no_record", "none", "本次启动后尚无记录")
    blocked_code = memory.get("config_blocked_code")
    if blocked_code:
        if fetched is None:
            return node("failed", "fail", "引擎不可用，暂无数据", blocked_code)
        return node("stale", "warn", "引擎不可用，旧数据仍可看", blocked_code, fetched)
    code = memory["error_code"]
    if code in ENGINE_CONFIG_BLOCKED_CODES:
        if fetched is None:
            return node("failed", "fail", "引擎不可用，暂无数据", code)
        return node("stale", "warn", "引擎不可用，旧数据仍可看", code, fetched)
    if memory["refreshing"]:
        return node("refreshing", "ok", "刷新中", None, fetched)
    if pending_verify or memory.get("pending_verify"):
        return node("verifying", "wait", "待验证", None, fetched)
    if code == "collection_priority":
        return node("waiting", "wait", "采集优先", "下次", memory["next_attempt_at"])
    if code == "browser_busy":
        return node("waiting", "wait", "浏览器繁忙", "下次", memory["next_attempt_at"])
    if memory["deferred"] or code in ("source_busy", "source_cooldown"):
        wait_label = (
            WAIT_REASON_LABELS["server_retry_after"]
            if code == "server_retry_after"
            else WAIT_REASON_LABELS["rate_limit"]
            if code == "http_429"
            else WAIT_REASON_LABELS["site_cooldown"]
            if code in ("access_challenge", "http_403")
            else "共享退避"
        )
        return node("waiting", "wait", wait_label, "下次", memory["next_attempt_at"])
    if memory["failures"] and code:
        if fetched is None:
            return node("failed", "fail", "刷新失败，暂无数据", code)
        return node("stale", "warn", "刷新失败，旧数据仍可看", code, fetched)
    if not viewing:
        return node("idle", "none", "无人查看，暂停刷新", None, fetched)
    if fetched is None:
        return node("no_record", "none", "尚无快照")
    if period_id in source.staggered and at >= fetched + interval:
        return node("staggered", "wait", "正常错开", None, fetched)
    return node("ok", "ok", "正常", None, fetched)


def _hotlists(session, engine, observed, at):
    visible = dict(hotlist_catalog(engine))
    snapshots = {
        (row.website_id, row.provider_id, row.period): row
        for row in session.scalars(select(HotlistSnapshot))
    }
    runtime_states = {row.website_id: row for row in session.scalars(select(HotlistRuntimeState))}
    sites = []
    for installation, website in session.execute(
        select(WebsiteInstallation, Website)
        .join(Website, Website.id == WebsiteInstallation.website_id)
        .order_by(WebsiteInstallation.position, Website.id)
    ):
        source = HOTLIST_SOURCES.get(website.id)
        if source is None or website.id not in visible:
            continue
        policy = configuration(website.id, installation.hotlist_settings)
        hotlist_engine_id, effective_engine_id = resolve_hotlist_engine(session, website.id)
        engine_snap = snapshot_engine(session, effective_engine_id)
        rt = runtime_states.get(website.id)
        rt_gen = int(rt.state_generation or 1) if rt is not None else 1
        rt_reset_at = rt.state_reset_at if rt is not None else None
        rt_reset_reason = rt.state_reset_reason if rt is not None else None
        wait_detail = request_state_detail(session, website.id, at, auxiliary=True)
        lists = []
        for period in policy["periods"]:
            key = website.id, source.provider_id, period["id"]
            snap_row = snapshots.get(key)
            fetched_at = snap_row.fetched_at if snap_row is not None else None
            raw_memory = observed["lists"].get(key)
            # If persisted generation moved ahead of in-memory state, treat old memory as reset.
            if raw_memory is not None and int(raw_memory.get("state_generation", 1)) < rt_gen:
                memory = None
                pending_verify = bool(
                    fetched_at is None or (rt_reset_at and fetched_at < rt_reset_at)
                )
            else:
                memory = raw_memory
                pending_verify = bool(
                    (
                        memory is None
                        and rt_reset_at is not None
                        and (fetched_at is None or fetched_at < rt_reset_at)
                    )
                    or (memory is not None and memory.get("pending_verify"))
                )
            last_engine = memory.get("last_engine_id") if memory else None
            snapshot_engine_id = (
                (snap_row.engine_id or ENGINE_HTTPX) if snap_row is not None else None
            )
            actual_engine = last_engine or snapshot_engine_id or effective_engine_id
            item_count = (
                memory.get("item_count")
                if memory and memory.get("item_count") is not None
                else (
                    len(snap_row.items)
                    if snap_row is not None and isinstance(snap_row.items, list)
                    else None
                )
            )
            lists.append(
                {
                    "period": period["id"],
                    "period_label": period["label"],
                    "engine_id": actual_engine,
                    "engine_label": ENGINE_LABELS.get(actual_engine, actual_engine),
                    "configured_engine_id": effective_engine_id,
                    "configured_engine_label": ENGINE_LABELS.get(
                        effective_engine_id, effective_engine_id
                    ),
                    "last_engine_id": last_engine,
                    "last_engine_label": (
                        ENGINE_LABELS.get(last_engine, last_engine) if last_engine else None
                    ),
                    "snapshot_engine_id": snapshot_engine_id,
                    "snapshot_engine_label": (
                        ENGINE_LABELS.get(snapshot_engine_id, snapshot_engine_id)
                        if snapshot_engine_id
                        else None
                    ),
                    "failures": int(memory.get("failures", 0)) if memory else 0,
                    "pending_verify": pending_verify and engine_snap.available,
                    "http_status": memory.get("http_status") if memory else None,
                    "duration_ms": memory.get("duration_ms") if memory else None,
                    "connect_ms": memory.get("connect_ms") if memory else None,
                    "page_ms": memory.get("page_ms") if memory else None,
                    "item_count": item_count,
                    "next_attempt_at": (
                        memory.get("next_attempt_at")
                        if memory and (memory.get("next_attempt_at") or 0) > at
                        else None
                    ),
                    "error_code": (
                        engine_snap.blocked_code
                        if not engine_snap.available
                        else (
                            memory.get("config_blocked_code") or memory.get("error_code")
                            if memory
                            else None
                        )
                    ),
                    **_hotlist_node(
                        period["id"],
                        memory,
                        fetched_at,
                        period["interval_seconds"],
                        observed["viewing"],
                        source,
                        at,
                        engine_snap=engine_snap,
                        pending_verify=pending_verify,
                    ),
                }
            )
        sites.append(
            {
                "website_id": website.id,
                "name": website.name,
                "engine_id": hotlist_engine_id,
                "effective_engine_id": effective_engine_id,
                "engine_label": ENGINE_LABELS.get(effective_engine_id, effective_engine_id),
                "engine_status": engine_snap.blocked_code or "ok",
                "state_generation": rt_gen,
                "state_reset_at": rt_reset_at,
                "state_reset_reason": rt_reset_reason,
                "wait": {
                    "reason": wait_detail["reason"],
                    "label": WAIT_REASON_LABELS.get(wait_detail["reason"]),
                    "code": wait_detail["code"],
                    "until": wait_detail["until"] if wait_detail["until"] > at else None,
                    "site_limit_until": wait_detail["site_limit_until"] or None,
                    "site_limit_reason": wait_detail["site_limit_reason"],
                    "site_limit_label": WAIT_REASON_LABELS.get(wait_detail["site_limit_reason"]),
                    "site_limit_code": wait_detail["site_limit_code"],
                },
                "lists": lists,
            }
        )
    return sites


def _services(observed, at):
    failed = (observed["code"] or "").removesuffix("_stopped")
    if observed["status"] != "failed":
        failed = ""
    rows = []
    for name, label in SERVICES.items():
        actor = observed["actors"].get(name)
        row = {"id": name, "name": label, "last_loop_at": actor and actor["last_loop_at"]}
        if actor is None:
            row["state"] = "unknown"
        elif name == failed:
            row["state"] = "failed"
        elif not actor["alive"]:
            row.update(state="stopped_with", stopped_with=SERVICES.get(failed))
        elif stalled(actor, observed["started_at"], at):
            row["state"] = "stalled"
        else:
            row["state"] = "running"
        rows.append(row)
    return rows


def _source_handling(session, key, guide, at):
    source, state = session.get(Source, key), session.get(SourceState, key)
    rss_engine_id, _ = website_engine_settings(session, source.website_id)
    engine_snap = snapshot_engine(session, rss_engine_id)
    return {
        "status": guide.handling,
        "hint": None,
        "next_attempt_at": (
            next_source_attempt(session, state, source.website_id, at)
            if engine_snap.available
            else None
        ),
        "failures": state.failures,
    }


def _delivery_handling(session, key, guide, since, *, code=None):
    """Judge active delivery fault state alongside config revisions, open retries, and probes."""
    target = session.get(NotificationTarget, key)
    outcome = {"status": VERIFYING, "next_attempt_at": None, "failures": None}
    tested = session.scalar(
        select(func.max(TargetTestAttempt.finished_at)).where(
            TargetTestAttempt.target_id == key,
            TargetTestAttempt.result == "success",
            TargetTestAttempt.finished_at >= since,
        )
    )
    if tested is not None:
        return {**outcome, "hint": "目标测试已通过，下次发送成功后自动恢复"}
    revision = session.scalar(
        select(Outbox.target_snapshot["revision"].as_integer())
        .join(DeliveryAttempt, DeliveryAttempt.event_id == Outbox.id)
        .where(Outbox.target_id == key)
        .order_by(DeliveryAttempt.id.desc())
        .limit(1)
    )
    if revision is not None and revision < target.revision:
        return {**outcome, "hint": "配置已在故障后修改，执行目标测试或下次发送成功后恢复"}
    if guide.handling == ACTION:
        return {
            **outcome,
            "status": ACTION,
            "hint": "修改目标配置后，执行目标测试或等待下次发送成功恢复",
        }
    earliest = session.scalar(
        select(func.min(Outbox.available_at)).where(
            Outbox.target_id == key, Outbox.status.in_(OPEN_OUTBOX)
        )
    )
    if earliest is None:
        if (
            target is not None
            and target.kind in PROBEABLE_KINDS
            and code not in NON_PROBEABLE_CODES
        ):
            return {
                **outcome,
                "hint": "已没有待重试的消息，后台将定期低频探活，也可通过目标测试或重发立即恢复",
            }
        return {
            **outcome,
            "hint": "已没有待重试的消息，可通过目标测试、重发或下次自动发送成功恢复",
        }
    return {**outcome, "status": AUTO, "hint": None, "next_attempt_at": earliest}


def _problem_guide_view(kind, guide, handling_info):
    view = guide_view(guide)
    if (
        kind == "delivery"
        and handling_info.get("status") == VERIFYING
        and handling_info.get("next_attempt_at") is None
        and guide.handling == AUTO
    ):
        # Avoid telling the user to "wait for automatic retries" after retries are exhausted.
        steps = [step for step in view["steps"] if step != "等待自动重试"]
        if not any("目标测试" in step for step in steps):
            steps.insert(0, "用目标测试确认连通性，测试通过后会立即标记恢复")
        else:
            steps = [
                "用目标测试确认连通性（测试通过即自动标记恢复）" if "目标测试" in step else step
                for step in steps
            ]
        steps.append("可在“通知记录”中查看并手动重发之前失败的消息，重发成功也会自动恢复")
        view["steps"] = steps
    return view


def reset_target_fault(session, target_id: str, *, at: float) -> dict:
    """Archive an active delivery fault for a notification target without faking recovery."""
    target = session.get(NotificationTarget, target_id)
    if target is None or target.deleted_at is not None or target.kind == "mock":
        raise MissingProblem("通知目标不存在。")
    archived_event_id = close_fault(
        session, "delivery:" + target_id, reason_code="manual_reset", at=at
    )
    return {
        "ok": True,
        "target_id": target_id,
        "reset_at": at,
        "fault_archived": archived_event_id is not None,
    }


def _handling(session, kind, key, guide, since, at, *, code=None):
    if kind == "source":
        return _source_handling(session, key, guide, at)
    if kind == "delivery":
        return _delivery_handling(session, key, guide, since, code=code)
    return {"status": ACTION, "hint": None, "next_attempt_at": None, "failures": None}


def _fault_event_id(session, component, generation):
    return session.scalar(
        select(SystemEvent.id).where(
            SystemEvent.component == component,
            SystemEvent.generation == generation,
            SystemEvent.phase == "fault",
        )
    )


def _open_fault_id(session, component):
    state = session.get(SystemState, component)
    if state is None or not state.fault:
        return None
    return _fault_event_id(session, component, state.generation)


def _runtime_problems(session, observed, at):
    if observed["status"] == "failed":
        code = observed["code"]
        name = (code or "").removesuffix("_stopped")
        component = "runtime:" + name
        state = session.get(SystemState, component)
        guide = runtime_guide(code)
        return [
            {
                "key": component,
                "kind": "runtime",
                "event_id": _fault_event_id(session, component, state.generation)
                if state is not None
                else None,
                "label": SERVICES.get(name, name) + "服务",
                "code": code,
                "stage": guide.stage,
                "summary": guide.summary,
                "since": state.updated_at if state is not None else observed["started_at"],
                "status": ACTION,
                "hint": "重启容器后恢复",
                "next_attempt_at": None,
                "failures": None,
                "guide": guide_view(guide),
            }
        ]
    guide = runtime_guide("loop_stalled")
    return [
        {
            "key": "stall:" + name,
            "kind": "stall",
            # Set once the stall watch has recorded it (within its check interval).
            "event_id": _open_fault_id(session, STALL_PREFIX + name),
            "label": SERVICES.get(name, name) + "服务",
            "code": "loop_stalled",
            "stage": guide.stage,
            "summary": guide.summary,
            "since": actor["last_loop_at"] or observed["started_at"],
            "status": ACTION,
            "hint": None,
            "next_attempt_at": None,
            "failures": None,
            "guide": guide_view(guide),
        }
        for name, actor in observed["actors"].items()
        if stalled(actor, observed["started_at"], at)
    ]


# Storage faults raised outside the background actors, with how each one clears.
STORAGE_HINTS = {
    DISK_COMPONENT: "释放磁盘空间后自动恢复",
    BACKUP_COMPONENT: "下次备份成功后自动恢复",
}


def _storage_problems(session):
    problems = []
    for component, hint in STORAGE_HINTS.items():
        state = session.get(SystemState, component)
        if state is None or not state.fault:
            continue
        guide = runtime_guide(state.code)
        problems.append(
            {
                "key": state.component,
                "kind": "runtime",
                "event_id": _fault_event_id(session, state.component, state.generation),
                "label": state.label,
                "code": state.code,
                "stage": guide.stage,
                "summary": guide.summary,
                "since": state.updated_at,
                "status": ACTION,
                "hint": hint,
                "next_attempt_at": None,
                "failures": None,
                "guide": guide_view(guide),
            }
        )
    return problems


def _problems(session, observed, at):
    # Storage faults are reported even when the background has stopped: they may be the cause.
    problems = _runtime_problems(session, observed, at) + _storage_problems(session)
    # A stopped background is the single root cause; older faults cannot retry meanwhile.
    if observed["active"]:
        for state in session.scalars(select(SystemState).where(SystemState.fault.is_(True))):
            kind, _, key = state.component.partition(":")
            if kind not in ("source", "delivery") or not object_active(session, kind, key):
                continue
            guide = guide_for(kind, state.code)
            handling_info = _handling(
                session, kind, key, guide, state.updated_at, at, code=state.code
            )
            problems.append(
                {
                    "key": state.component,
                    "kind": kind,
                    "event_id": _fault_event_id(session, state.component, state.generation),
                    "label": state.label,
                    "code": state.code,
                    "stage": guide.stage,
                    "summary": guide.summary,
                    "since": state.updated_at,
                    "guide": _problem_guide_view(kind, guide, handling_info),
                    **handling_info,
                }
            )
    return sorted(problems, key=lambda row: (STATUS_ORDER[row["status"]], -(row["since"] or 0)))


def _alerts(session):
    settings = session.get(AlertSettings, 1)
    ready = 0
    for key in settings.target_ids:
        target = session.get(NotificationTarget, key)
        if target and target.deleted_at is None and target.enabled and target.config_ciphertext:
            ready += 1
    return {"enabled": settings.enabled, "ready_targets": ready}


def status(engine, observed, hotlists, *, at):
    with read_session(engine) as session:
        return {
            "checked_at": at,
            "runtime": {
                "active": observed["active"],
                "status": observed["status"],
                "code": observed["code"],
            },
            "problems": _problems(session, observed, at),
            "sources": _sources(session, observed["active"], at),
            "targets": _targets(session, at),
            "hotlists": _hotlists(session, engine, hotlists, at),
            "services": _services(observed, at),
            "alerts": _alerts(session),
        }


def _problem_state(session, fault, terminal, kind, key):
    if terminal is not None:
        return "archived" if terminal.phase == "closed" else "recovered"
    state = session.get(SystemState, fault.component)
    if state is None or not state.fault or state.generation != fault.generation:
        return "recovered"
    return "ongoing" if object_active(session, kind, key) else "paused"


def _recovery_of(fault_alias):
    terminal = aliased(SystemEvent)
    return terminal, and_(
        terminal.component == fault_alias.component,
        terminal.generation == fault_alias.generation,
        terminal.phase.in_(("recovery", "closed")),
    )


def problem_history(engine, *, at, kind="", days=7, show_short=False, page=1, page_size=20):
    fault = aliased(SystemEvent)
    recovery, joined = _recovery_of(fault)
    kinds = [kind] if kind else PROBLEM_KINDS
    conditions = [
        fault.phase == "fault",
        fault.at >= at - days * 86400,
        or_(*(fault.component.startswith(item + ":", autoescape=True) for item in kinds)),
    ]
    if not show_short:
        short = func.max(SHORT_PROBLEM_SECONDS, next_round_seconds(fault.component))
        # Explicitly archived faults are never counted as auto-recovered brief blips.
        conditions.append(
            or_(
                recovery.id.is_(None),
                recovery.phase == "closed",
                recovery.at - fault.at >= short,
            )
        )
    with read_session(engine) as session:
        total = session.scalar(
            select(func.count()).select_from(fault).outerjoin(recovery, joined).where(*conditions)
        )
        rows = session.execute(
            select(fault, recovery)
            .outerjoin(recovery, joined)
            .where(*conditions)
            .order_by(fault.at.desc(), fault.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        keys = [row[0].id for row in rows]
        results = {key: {} for key in keys}
        if keys:
            for key, result, count in session.execute(
                select(AlertDelivery.event_id, AlertDelivery.result, func.count())
                .where(AlertDelivery.event_id.in_(keys))
                .group_by(AlertDelivery.event_id, AlertDelivery.result)
            ):
                results[key][result] = count
        items = []
        for event, ended in rows:
            item_kind, _, key = event.component.partition(":")
            close_reason = ended.code if ended is not None and ended.phase == "closed" else None
            items.append(
                {
                    "id": event.id,
                    "kind": item_kind,
                    "label": event.label,
                    "code": event.code,
                    "summary": guide_for(item_kind, event.code).summary,
                    "status": _problem_state(session, event, ended, item_kind, key),
                    "close_reason": close_reason,
                    "close_reason_label": CLOSE_REASON_LABELS.get(close_reason)
                    if close_reason
                    else None,
                    "started_at": event.at,
                    "ended_at": ended.at if ended is not None else None,
                    "alerts": results[event.id],
                }
            )
        return {"total": total, "page": page, "page_size": page_size, "items": items}


def _run_view(run, metric=None):
    engine_id = metric.engine_id if metric is not None else ENGINE_HTTPX
    extra = {
        "engine_id": engine_id,
        "engine_label": ENGINE_LABELS.get(engine_id, engine_id),
        "http_status": metric.http_status if metric is not None else None,
        "duration_ms": metric.duration_ms if metric is not None else None,
        "connect_ms": metric.connect_ms if metric is not None else None,
        "page_ms": metric.page_ms if metric is not None else None,
        "item_count": run.raw_count if run.status == "success" else None,
        "code": run.code,
    }
    if run.status == "success":
        return {
            "at": run.at,
            "tone": "ok",
            "label": "成功",
            "text": f"{run.raw_count} 条 · 新帖 {run.new_posts} · 命中 {run.hit_count}",
            **extra,
        }
    return {"at": run.at, "tone": "fail", "label": "失败", "text": run.code or "", **extra}


def _recent(session, kind, key, end):
    if kind == "source":
        rows = session.execute(
            select(SourceRun, SourceRunMetric)
            .outerjoin(SourceRunMetric, SourceRunMetric.run_id == SourceRun.id)
            .where(SourceRun.source_id == key, SourceRun.at <= end)
            .order_by(SourceRun.id.desc())
            .limit(8)
        )
        return [_run_view(run, metric) for run, metric in rows]
    if kind == "delivery":
        attempts = session.scalars(
            select(DeliveryAttempt)
            .join(Outbox, Outbox.id == DeliveryAttempt.event_id)
            .where(Outbox.target_id == key, DeliveryAttempt.started_at <= end)
            .order_by(DeliveryAttempt.id.desc())
            .limit(8)
        )
        return [
            {
                "at": attempt.finished_at or attempt.started_at,
                "tone": RESULT_LABELS.get(attempt.result, ("none", attempt.result))[0],
                "label": RESULT_LABELS.get(attempt.result, ("none", attempt.result))[1],
                "text": attempt.error_code or "",
            }
            for attempt in attempts
        ]
    return []


def _alert_rows(session, events):
    rows = session.execute(
        select(AlertDelivery, SystemEvent.phase)
        .join(SystemEvent, SystemEvent.id == AlertDelivery.event_id)
        .where(SystemEvent.id.in_([event.id for event in events]))
        .order_by(SystemEvent.at, AlertDelivery.id)
        .limit(50)
    )
    return [
        {
            "phase": phase,
            "target_name": item.target_snapshot.get("name", ""),
            "kind": item.target_snapshot.get("kind"),
            "result": item.result,
            "error_code": item.error_code,
            "finished_at": item.finished_at,
        }
        for item, phase in rows
    ]


def _verification(session, kind, key, guide):
    if guide.verify is None:
        return None
    if kind == "source":
        source = session.get(Source, key)
        return {"kind": guide.verify, "website_id": source.website_id} if source else None
    if kind == "delivery":
        target = session.get(NotificationTarget, key)
        active = target is not None and target.deleted_at is None
        return {"kind": guide.verify, "target_id": key} if active else None
    return {"kind": guide.verify}


def _crash_near(crashes, name, at):
    nearby = [
        row
        for row in crashes
        if row.get("actor") == name
        and isinstance(row.get("at"), int | float)
        and abs(row["at"] - at) <= 60
    ]
    return min(nearby, key=lambda row: abs(row["at"] - at), default=None)


def problem_detail(engine, key, crashes, *, at):
    with read_session(engine) as session:
        fault = session.get(SystemEvent, key)
        if fault is None or fault.phase != "fault":
            raise MissingProblem("问题不存在或已清理。")
        kind, _, object_key = fault.component.partition(":")
        terminal = session.scalar(
            select(SystemEvent).where(
                SystemEvent.component == fault.component,
                SystemEvent.generation == fault.generation,
                SystemEvent.phase.in_(("recovery", "closed")),
            )
        )
        state = _problem_state(session, fault, terminal, kind, object_key)
        current = session.get(SystemState, fault.component)
        code = current.code if state == "ongoing" and current is not None else fault.code
        guide = guide_for(kind, code)
        end = terminal.at if terminal is not None else at
        handling = (
            _handling(session, kind, object_key, guide, fault.at, at, code=code)
            if state == "ongoing"
            else {}
        )
        close_reason = (
            terminal.code if terminal is not None and terminal.phase == "closed" else None
        )
        failures = None
        if kind == "source":
            failures = session.scalar(
                select(func.count())
                .select_from(SourceRun)
                .where(
                    SourceRun.source_id == object_key,
                    SourceRun.status == "failure",
                    SourceRun.at >= fault.at,
                    SourceRun.at <= end,
                )
            )
        return {
            "id": fault.id,
            "kind": kind,
            "label": fault.label,
            "status": state,
            "close_reason": close_reason,
            "close_reason_label": CLOSE_REASON_LABELS.get(close_reason) if close_reason else None,
            "handling": handling.get("status"),
            "hint": handling.get("hint"),
            "next_attempt_at": handling.get("next_attempt_at"),
            "first_code": fault.code,
            "code": code,
            "started_at": fault.at,
            "ended_at": terminal.at if terminal is not None else None,
            "failures": failures,
            "guide": _problem_guide_view(kind, guide, handling)
            if state == "ongoing"
            else guide_view(guide),
            "recent": _recent(session, kind, object_key, end),
            # Fault, any reminders and the recovery of this one problem.
            "alerts": _alert_rows(
                session,
                session.scalars(
                    select(SystemEvent).where(
                        SystemEvent.component == fault.component,
                        SystemEvent.generation == fault.generation,
                    )
                ).all(),
            ),
            "verify": _verification(session, kind, object_key, guide),
            "crash": _crash_near(crashes, object_key, fault.at) if kind == "runtime" else None,
        }
