"""Explicit RSS diagnostics with persistent cooldown and protected Retry-After."""

import math
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from seekbell.collectors.base import ENGINE_LABELS, classify_external_service_status
from seekbell.collectors.manager import snapshot_engine
from seekbell.db.models import (
    Source,
    SourceProbe,
    SourceState,
    WebsiteInstallation,
)
from seekbell.db.transactions import database_call, write_session
from seekbell.domain.errors import SourceDeferred, SourceFailure
from seekbell.services.collectors import website_engine_settings
from seekbell.services.request_budget import (
    REQUEST_GAP,
    WAIT_REASON_LABELS,
    record_retry_after,
    request_state,
    request_state_detail,
)
from seekbell.services.runtime_state import source_cycle_matches
from seekbell.sites.labels import website_label
from seekbell.sites.registry import BUILTIN_ADAPTERS

TEST_COOLDOWN_SECONDS = 2


class ProbeConflict(Exception):
    def __init__(self, message, retry_after=None):
        self.retry_after = math.ceil(retry_after) if retry_after is not None else None
        super().__init__(message)


def _linuxdo_manual_wait(session: Session, probe, at: float) -> dict:
    """Manual probe wait detail for LINUX DO (explicit Retry-After + uniform 2s cooldown/gap)."""
    own = (
        (probe.finished_at if probe.finished_at is not None else probe.started_at)
        + TEST_COOLDOWN_SECONDS
        if probe is not None
        else 0.0
    )
    detail = request_state_detail(session, "linuxdo", at, manual=True)
    until = max(own, detail["until"])
    if until <= at:
        reason, code = None, None
    elif (
        detail["reason"] == "server_retry_after"
        and detail["until"] > at
        and detail["until"] >= own - 1.0
    ):
        reason, code = "server_retry_after", "server_retry_after"
    elif (
        detail["until"] >= own
        and detail["reason"] == "manual_cooldown"
        or (probe is not None and own == until and own > at)
    ):
        reason, code = "manual_cooldown", "manual_cooldown"
    else:
        reason, code = "request_gap", "source_cooldown"
    return {
        "until": until,
        "reason": reason,
        "code": code,
        "label": WAIT_REASON_LABELS.get(reason),
        "site_limit_until": detail["site_limit_until"] or None,
        "site_limit_reason": detail["site_limit_reason"],
        "site_limit_label": WAIT_REASON_LABELS.get(detail["site_limit_reason"]),
        "site_limit_code": detail["site_limit_code"],
    }


def probe_view(
    probe,
    *,
    source=None,
    state=None,
    configured_engine_id=None,
    engine_available=True,
    wait=None,
):
    if probe is None:
        return None
    engine_id = probe.engine_id or "httpx"
    cfg_engine_id = configured_engine_id or engine_id
    current_gen = int(state.state_generation or 1) if state is not None else 1
    probe_gen = probe.state_generation
    is_current_cycle = (
        ((probe_gen or 1) == current_gen)
        and (
            state is None
            or state.state_reset_at is None
            or probe.started_at >= state.state_reset_at
        )
        and engine_id == cfg_engine_id
    )
    website_id = source.website_id if source is not None else None
    return {
        "started_at": probe.started_at,
        "finished_at": probe.finished_at,
        "next_attempt_at": probe.next_attempt_at,
        "status": probe.status,
        "code": probe.code,
        "item_count": probe.item_count,
        "engine_id": engine_id,
        "engine_label": ENGINE_LABELS.get(engine_id, engine_id),
        "configured_engine_id": cfg_engine_id,
        "configured_engine_label": ENGINE_LABELS.get(cfg_engine_id, cfg_engine_id),
        "external_service_status": classify_external_service_status(
            engine_id,
            status=probe.status,
            code=probe.code,
            http_status=probe.http_status,
            available=engine_available if engine_id == cfg_engine_id else True,
        ),
        "data_format": "rss",
        "source_url": source.url if source is not None else None,
        "source_label": (website_label(website_id) + " 官方 RSS") if website_id else "官方 RSS",
        "duration_ms": probe.duration_ms,
        "connect_ms": probe.connect_ms,
        "page_ms": probe.page_ms,
        "http_status": probe.http_status,
        "state_generation": probe_gen,
        "current_generation": current_gen,
        "is_current_cycle": is_current_cycle,
        "wait_reason": wait["reason"] if wait else None,
        "wait_label": wait["label"] if wait else None,
        "wait_code": wait["code"] if wait else None,
        "site_limit_until": wait["site_limit_until"] if wait else None,
        "site_limit_reason": wait["site_limit_reason"] if wait else None,
        "site_limit_label": wait["site_limit_label"] if wait else None,
    }


def next_test_at(session, source, state, probe, at):
    if source.website_id == "linuxdo":
        return _linuxdo_manual_wait(session, probe, at)["until"]
    detail = request_state_detail(session, source.website_id, at, manual=True)
    return max(probe_due(probe), detail["retry_after_until"])


def get_probe(engine, website_id, *, at=None):
    now = time.time() if at is None else at
    with Session(engine) as session:
        source = session.scalar(select(Source).where(Source.website_id == website_id))
        if source is None or session.get(WebsiteInstallation, website_id) is None:
            raise ProbeConflict("请先添加内置网站。")
        probe = session.get(SourceProbe, source.id)
        if probe is None:
            return None
        state = session.get(SourceState, source.id)
        rss_engine_id, _ = website_engine_settings(session, website_id)
        snap = snapshot_engine(session, rss_engine_id)
        wait = _linuxdo_manual_wait(session, probe, now) if website_id == "linuxdo" else None
        result = probe_view(
            probe,
            source=source,
            state=state,
            configured_engine_id=rss_engine_id,
            engine_available=snap.available,
            wait=wait,
        )
        if result:
            result["next_attempt_at"] = (
                wait["until"]
                if wait is not None
                else next_test_at(session, source, state, probe, now)
            )
        return result


def probe_due(probe):
    if probe is None:
        return 0
    return max(
        probe.next_attempt_at if probe.status == "failure" else 0,
        (probe.finished_at if probe.finished_at is not None else probe.started_at)
        + TEST_COOLDOWN_SECONDS,
    )


def probe_backoff(probe):
    return probe.next_attempt_at if probe is not None and probe.status == "failure" else 0


def next_source_attempt(session, state, website_id, at):
    """The earliest automatic poll allowed by backoff, a failed probe and origin limits."""
    return max(
        state.next_attempt_at,
        probe_backoff(session.get(SourceProbe, state.source_id)),
        request_state(session, website_id, at)[0],
    )


def test_due(state, probe):
    return max(state.next_attempt_at if state.failures else 0, probe_due(probe))


def reserve(engine, source_id, at):
    with write_session(engine) as session:
        source = session.get(Source, source_id)
        if source is None or session.get(WebsiteInstallation, source.website_id) is None:
            raise ProbeConflict("请先添加内置网站。")
        state = session.get(SourceState, source_id)
        probe = session.get(SourceProbe, source_id)
        next_at = next_test_at(session, source, state, probe, at)
        if at < next_at:
            delay = next_at - at
            reason = f"连接测试操作过于频繁（每 {TEST_COOLDOWN_SECONDS} 秒最多一次）"
            if source.website_id == "linuxdo":
                wait = _linuxdo_manual_wait(session, probe, at)
                if wait["reason"] == "server_retry_after":
                    code_hint = wait["site_limit_code"]
                    reason = (
                        f"来源要求稍后再试（{code_hint}），连接测试也需等待"
                        if code_hint and code_hint != "server_retry_after"
                        else "来源要求稍后再试，连接测试也需等待"
                    )
                elif wait["reason"] == "manual_cooldown":
                    reason = f"连接测试操作过于频繁（每 {TEST_COOLDOWN_SECONDS} 秒最多一次）"
                else:
                    reason = "正在等待同站请求间隔，请稍后重试"
            else:
                detail = request_state_detail(session, source.website_id, at, manual=True)
                own_base = (
                    (probe.finished_at if probe.finished_at is not None else probe.started_at)
                    + TEST_COOLDOWN_SECONDS
                    if probe is not None
                    else 0.0
                )
                if detail["retry_after_until"] > at and detail["retry_after_until"] >= own_base:
                    code_hint = detail["site_limit_code"] or (
                        probe.code if probe and probe.status == "failure" else state.last_error_code
                    )
                    reason = (
                        f"来源要求稍后再试（{code_hint}），连接测试也需等待"
                        if code_hint and code_hint != "server_retry_after"
                        else "来源要求稍后再试，连接测试也需等待"
                    )
                elif (
                    probe
                    and probe.status == "failure"
                    and probe.code
                    and probe.next_attempt_at > own_base
                ):
                    reason = f"来源要求稍后再试（{probe.code}），连接测试也需等待"
            raise ProbeConflict(f"{reason}；约 {math.ceil(delay)} 秒后可再次测试。", delay)
        rss_engine_id, _ = website_engine_settings(session, source.website_id)
        engine_snap = snapshot_engine(session, rss_engine_id)
        if not engine_snap.available:
            raise ProbeConflict(
                f"当前所选采集引擎（{ENGINE_LABELS.get(rss_engine_id, rss_engine_id)}）不可用"
                f"（{engine_snap.blocked_reason or '未配置'}），请先到系统设置 → 采集引擎检查。"
            )
        if probe is None:
            probe = SourceProbe(source_id=source_id)
            session.add(probe)
        current_gen = int(state.state_generation or 1)
        cooldown = TEST_COOLDOWN_SECONDS
        probe.started_at, probe.finished_at = at, None
        probe.next_attempt_at = at + cooldown
        probe.status, probe.code, probe.item_count = "unknown", "check_not_completed", None
        probe.engine_id = engine_snap.engine_id
        probe.duration_ms = probe.connect_ms = probe.page_ms = probe.http_status = None
        probe.state_generation = current_gen
        return source.website_id, source.url, engine_snap, current_gen


def finish(
    engine,
    source_id,
    at,
    *,
    count=None,
    error=None,
    metrics=None,
    expected_generation=None,
    expected_engine_id=None,
):
    with write_session(engine) as session:
        source = session.get(Source, source_id)
        state = session.get(SourceState, source_id)
        probe = session.get(SourceProbe, source_id)
        rss_engine_id, _ = website_engine_settings(session, source.website_id)
        snap = snapshot_engine(session, rss_engine_id)
        installed_now = session.get(WebsiteInstallation, source.website_id) is not None
        stale = (
            not installed_now
            or probe is None
            or (
                expected_generation is not None
                and int(state.state_generation or 1) != expected_generation
            )
            or (expected_engine_id is not None and rss_engine_id != expected_engine_id)
        )
        if stale:
            # Do not overwrite a newer cycle's probe or schedule; return truthful transient summary.
            used_engine = (
                (error.engine if error and error.engine else None)
                or (metrics.get("engine_id") if metrics else None)
                or expected_engine_id
                or "httpx"
            )
            http_status = (
                error.http_status
                if error is not None
                else (metrics.get("http_status") if metrics else None)
            )
            status_str = "failure" if error else "success"
            code_str = error.code if error else None
            return {
                "started_at": at,
                "finished_at": at,
                "next_attempt_at": at,
                "status": status_str,
                "code": code_str,
                "item_count": None if error else count,
                "engine_id": used_engine,
                "engine_label": ENGINE_LABELS.get(used_engine, used_engine),
                "configured_engine_id": rss_engine_id,
                "configured_engine_label": ENGINE_LABELS.get(rss_engine_id, rss_engine_id),
                "external_service_status": classify_external_service_status(
                    used_engine, status=status_str, code=code_str, http_status=http_status
                ),
                "data_format": "rss",
                "source_url": source.url,
                "source_label": website_label(source.website_id) + " 官方 RSS",
                "duration_ms": (
                    error.duration_ms
                    if error is not None
                    else (metrics.get("duration_ms") if metrics else None)
                ),
                "connect_ms": (
                    error.connect_ms
                    if error is not None
                    else (metrics.get("connect_ms") if metrics else None)
                ),
                "page_ms": (
                    error.page_ms
                    if error is not None
                    else (metrics.get("page_ms") if metrics else None)
                ),
                "http_status": http_status,
                "state_generation": expected_generation,
                "current_generation": int(state.state_generation or 1),
                "is_current_cycle": False,
                "wait_reason": None,
                "wait_label": None,
                "wait_code": None,
                "site_limit_until": None,
                "site_limit_reason": None,
                "site_limit_label": None,
            }
        linuxdo = source.website_id == "linuxdo"
        probe.finished_at = at
        probe.next_attempt_at = max(probe.next_attempt_at, at + TEST_COOLDOWN_SECONDS)
        if expected_generation is not None:
            probe.state_generation = expected_generation
        if metrics:
            probe.engine_id = metrics.get("engine_id") or probe.engine_id or "httpx"
            probe.duration_ms = metrics.get("duration_ms")
            probe.connect_ms = metrics.get("connect_ms")
            probe.page_ms = metrics.get("page_ms")
            probe.http_status = metrics.get("http_status")
        if error:
            probe.status, probe.code, probe.item_count = "failure", error.code, None
            if error.engine:
                probe.engine_id = error.engine
            if error.duration_ms is not None:
                probe.duration_ms = error.duration_ms
            if error.connect_ms is not None:
                probe.connect_ms = error.connect_ms
            if error.page_ms is not None:
                probe.page_ms = error.page_ms
            if error.http_status is not None:
                probe.http_status = error.http_status
            if error.retry_after:
                until = record_retry_after(
                    session, source.website_id, error.retry_after, at=at, code=error.code
                )
                probe.next_attempt_at = max(probe.next_attempt_at, until)
            if linuxdo:
                probe.next_attempt_at = max(
                    probe.next_attempt_at, request_state(session, "linuxdo", at, manual=True)[0]
                )
        else:
            probe.status, probe.code, probe.item_count = "success", None, count
            if linuxdo and state.failures:
                # Schedule a real collection; leave failure/baseline/history
                # evidence untouched until that collection actually succeeds.
                state.next_attempt_at = min(state.next_attempt_at, at + REQUEST_GAP)
        wait = _linuxdo_manual_wait(session, probe, at) if linuxdo else None
        return probe_view(
            probe,
            source=source,
            state=state,
            configured_engine_id=rss_engine_id,
            engine_available=snap.available,
            wait=wait,
        )


def finish_deferred(
    engine,
    source_id,
    at,
    error,
    *,
    engine_id=None,
    duration_ms=None,
    expected_generation=None,
    expected_engine_id=None,
):
    with write_session(engine) as session:
        source = session.get(Source, source_id)
        state = session.get(SourceState, source_id)
        probe = session.get(SourceProbe, source_id)
        rss_engine_id, _ = website_engine_settings(session, source.website_id)
        snap = snapshot_engine(session, rss_engine_id)
        installed_now = session.get(WebsiteInstallation, source.website_id) is not None
        stale = (
            not installed_now
            or probe is None
            or (
                expected_generation is not None
                and int(state.state_generation or 1) != expected_generation
            )
            or (expected_engine_id is not None and rss_engine_id != expected_engine_id)
        )
        if stale:
            used_engine = engine_id or expected_engine_id or "httpx"
            return {
                "started_at": at,
                "finished_at": at,
                "next_attempt_at": error.next_attempt_at,
                "status": "deferred",
                "code": error.code,
                "item_count": None,
                "engine_id": used_engine,
                "engine_label": ENGINE_LABELS.get(used_engine, used_engine),
                "configured_engine_id": rss_engine_id,
                "configured_engine_label": ENGINE_LABELS.get(rss_engine_id, rss_engine_id),
                "external_service_status": classify_external_service_status(
                    used_engine, status="deferred", code=error.code
                ),
                "data_format": "rss",
                "source_url": source.url,
                "source_label": website_label(source.website_id) + " 官方 RSS",
                "duration_ms": duration_ms,
                "connect_ms": None,
                "page_ms": None,
                "http_status": None,
                "state_generation": expected_generation,
                "current_generation": int(state.state_generation or 1),
                "is_current_cycle": False,
                "wait_reason": None,
                "wait_label": None,
                "wait_code": None,
                "site_limit_until": None,
                "site_limit_reason": None,
                "site_limit_label": None,
            }
        probe.finished_at = at
        probe.next_attempt_at = error.next_attempt_at
        probe.status, probe.code, probe.item_count = "deferred", error.code, None
        if expected_generation is not None:
            probe.state_generation = expected_generation
        if engine_id is not None:
            probe.engine_id = engine_id
        if duration_ms is not None:
            probe.duration_ms = duration_ms
        wait = None
        if source.website_id == "linuxdo":
            wait = _linuxdo_manual_wait(session, probe, at)
            probe.next_attempt_at = max(probe.next_attempt_at, wait["until"])
        return probe_view(
            probe,
            source=source,
            state=state,
            configured_engine_id=rss_engine_id,
            engine_available=snap.available,
            wait=wait,
        )


async def check(runner):
    if runner._lock.locked():
        raise ProbeConflict("来源正在采集或测试，请稍后重试。")
    async with runner._lock:
        website_id, url, engine_snap, expected_gen = await database_call(
            reserve, runner.engine, runner.source_id, runner.clock()
        )

        def _still_current_session(session: Session) -> bool:
            return source_cycle_matches(
                session,
                runner.source_id,
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
                require_installed=True,
            )

        try:
            adapter = BUILTIN_ADAPTERS.get(website_id)
            if adapter is None or url != adapter.rss_url:
                raise SourceFailure("unsupported_source", engine=engine_snap.engine_id)
            batch, metrics = (
                await runner.fetch_batch_with_metrics(
                    adapter,
                    manual=True,
                    engine_snapshot=engine_snap,
                    is_current=_still_current_session,
                )
                if website_id == "linuxdo"
                else await runner.fetch_batch_with_metrics(
                    adapter, engine_snapshot=engine_snap, is_current=_still_current_session
                )
            )
        except SourceDeferred as error:
            return await database_call(
                finish_deferred,
                runner.engine,
                runner.source_id,
                runner.clock(),
                error,
                engine_id=engine_snap.engine_id,
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
            )
        except SourceFailure as error:
            if error.code == "browser_busy":
                now = runner.clock()
                return await database_call(
                    finish_deferred,
                    runner.engine,
                    runner.source_id,
                    now,
                    SourceDeferred(now + 5, "browser_busy"),
                    engine_id=error.engine or engine_snap.engine_id,
                    duration_ms=error.duration_ms,
                    expected_generation=expected_gen,
                    expected_engine_id=engine_snap.engine_id,
                )
            return await database_call(
                finish,
                runner.engine,
                runner.source_id,
                runner.clock(),
                error=error,
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
            )
        return await database_call(
            finish,
            runner.engine,
            runner.source_id,
            runner.clock(),
            count=len(batch.posts),
            metrics=metrics,
            expected_generation=expected_gen,
            expected_engine_id=engine_snap.engine_id,
        )
