"""Explicit community hotlist connection diagnostics, isolated from formal cache & schedule."""

from __future__ import annotations

import asyncio
import json
import math
import time

import httpx
from sqlalchemy.orm import Session

from seekbell.collectors.base import (
    ENGINE_HTTPX,
    ENGINE_LABELS,
    HOTLIST_ENGINE_FOLLOW,
    classify_external_service_status,
)
from seekbell.collectors.manager import snapshot_engine
from seekbell.db.models import (
    HotlistProbe,
    HotlistRuntimeState,
    WebsiteInstallation,
)
from seekbell.db.transactions import database_call, write_session
from seekbell.domain.errors import SourceDeferred, SourceFailure
from seekbell.services.collectors import resolve_hotlist_engine
from seekbell.services.request_budget import (
    WAIT_REASON_LABELS,
    record_hotlist_retry_after,
    request_state,
    request_state_detail,
)
from seekbell.services.runtime_state import get_hotlist_runtime_state, hotlist_cycle_matches
from seekbell.services.source_probe import (
    TEST_COOLDOWN_SECONDS,
    ProbeConflict,
    _linuxdo_manual_wait,
)
from seekbell.sites.hotlists import HOTLIST_SOURCES

PERIOD_LABELS = {"realtime": "实时", "hot": "热门", "daily": "每日", "weekly": "每周"}


def _period_label(period: str) -> str:
    return PERIOD_LABELS.get(period, period)


def hotlist_probe_view(
    probe: HotlistProbe | None,
    *,
    website_id: str,
    period: str,
    configured_hotlist_engine_id: str,
    effective_configured_engine_id: str,
    runtime_state: HotlistRuntimeState | None = None,
    engine_available: bool = True,
    wait: dict | None = None,
) -> dict | None:
    if probe is None:
        return None
    source = HOTLIST_SOURCES[website_id]
    engine_id = probe.engine_id or ENGINE_HTTPX
    current_gen = int(runtime_state.state_generation or 1) if runtime_state is not None else 1
    probe_gen = probe.state_generation
    is_current_cycle = (
        ((probe_gen or 1) == current_gen)
        and (
            runtime_state is None
            or runtime_state.state_reset_at is None
            or probe.started_at >= runtime_state.state_reset_at
        )
        and engine_id == effective_configured_engine_id
    )
    return {
        "website_id": website_id,
        "period": period,
        "period_label": _period_label(period),
        "started_at": probe.started_at,
        "finished_at": probe.finished_at,
        "next_attempt_at": probe.next_attempt_at,
        "status": probe.status,
        "code": probe.code,
        "item_count": probe.item_count,
        "engine_id": engine_id,
        "engine_label": ENGINE_LABELS.get(engine_id, engine_id),
        "configured_engine_id": effective_configured_engine_id,
        "configured_engine_label": ENGINE_LABELS.get(
            effective_configured_engine_id, effective_configured_engine_id
        ),
        "hotlist_engine_setting": configured_hotlist_engine_id,
        "follows_rss": configured_hotlist_engine_id == HOTLIST_ENGINE_FOLLOW,
        "external_service_status": classify_external_service_status(
            engine_id,
            status=probe.status,
            code=probe.code,
            http_status=probe.http_status,
            available=engine_available if engine_id == effective_configured_engine_id else True,
        ),
        "data_format": probe.data_format or source.format,
        "source_url": source.endpoints[period],
        "source_label": f"{source.provider} · {_period_label(period)}榜",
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


def _hotlist_manual_wait(session: Session, website_id: str, probe: HotlistProbe | None, at: float):
    if website_id == "linuxdo":
        return _linuxdo_manual_wait(session, probe, at)
    detail = request_state_detail(session, website_id, at, auxiliary=True)
    own = (
        (probe.finished_at if probe.finished_at is not None else probe.started_at)
        + TEST_COOLDOWN_SECONDS
        if probe is not None
        else 0.0
    )
    probe_wait = probe.next_attempt_at if (probe is not None and probe.status == "failure") else 0.0
    until = max(own, probe_wait, detail["retry_after_until"])
    if (
        detail["retry_after_until"] > at
        and detail["retry_after_until"] >= max(own, probe_wait) - 1.0
    ):
        return {
            "until": until,
            "reason": "server_retry_after",
            "code": "server_retry_after",
            "label": WAIT_REASON_LABELS.get("server_retry_after"),
            "site_limit_until": detail["retry_after_until"],
            "site_limit_reason": "server_retry_after",
            "site_limit_label": WAIT_REASON_LABELS.get("server_retry_after"),
            "site_limit_code": detail["site_limit_code"],
        }
    return {
        "until": until,
        "reason": None,
        "code": None,
        "label": None,
        "site_limit_until": detail["retry_after_until"] or None,
        "site_limit_reason": detail["site_limit_reason"],
        "site_limit_label": WAIT_REASON_LABELS.get(detail["site_limit_reason"]),
        "site_limit_code": detail["site_limit_code"],
    }


def _next_hotlist_test_at(session: Session, website_id: str, probe: HotlistProbe | None, at: float):
    return _hotlist_manual_wait(session, website_id, probe, at)["until"]


def get_hotlist_probe(
    engine, website_id: str, period: str | None = None, *, at: float | None = None
) -> dict | None:
    source = HOTLIST_SOURCES.get(website_id)
    if source is None:
        raise ProbeConflict("该网站未提供社区热榜。")
    target_period = period or source.default_period
    if target_period not in source.endpoints:
        raise ValueError("不支持的热榜周期。")
    now = time.time() if at is None else at
    with Session(engine) as session:
        if session.get(WebsiteInstallation, website_id) is None:
            raise ProbeConflict("请先添加内置网站。")
        probe = session.get(HotlistProbe, (website_id, target_period))
        if probe is None:
            return None
        rt = session.get(HotlistRuntimeState, website_id)
        hotlist_id, effective_id = resolve_hotlist_engine(session, website_id)
        snap = snapshot_engine(session, effective_id)
        wait = (
            _linuxdo_manual_wait(session, probe, now)
            if website_id == "linuxdo"
            else _hotlist_manual_wait(session, website_id, probe, now)
        )
        result = hotlist_probe_view(
            probe,
            website_id=website_id,
            period=target_period,
            configured_hotlist_engine_id=hotlist_id,
            effective_configured_engine_id=effective_id,
            runtime_state=rt,
            engine_available=snap.available,
            wait=wait,
        )
        if result:
            result["next_attempt_at"] = (
                wait["until"]
                if wait is not None
                else _next_hotlist_test_at(session, website_id, probe, now)
            )
        return result


def reserve(engine, website_id: str, period: str, at: float):
    source = HOTLIST_SOURCES.get(website_id)
    if source is None:
        raise ProbeConflict("该网站未提供社区热榜。")
    if period not in source.endpoints:
        raise ValueError("不支持的热榜周期。")
    with write_session(engine) as session:
        if session.get(WebsiteInstallation, website_id) is None:
            raise ProbeConflict("请先添加内置网站。")
        probe = session.get(HotlistProbe, (website_id, period))
        next_at = _next_hotlist_test_at(session, website_id, probe, at)
        if at < next_at:
            delay = next_at - at
            reason = f"热榜连接测试操作过于频繁（每 {TEST_COOLDOWN_SECONDS} 秒最多一次）"
            if website_id == "linuxdo":
                wait = _linuxdo_manual_wait(session, probe, at)
                if wait["reason"] == "server_retry_after":
                    code_hint = wait["site_limit_code"]
                    reason = (
                        f"来源要求稍后再试（{code_hint}），热榜连接测试也需等待"
                        if code_hint and code_hint != "server_retry_after"
                        else "来源要求稍后再试，热榜连接测试也需等待"
                    )
                elif wait["reason"] == "manual_cooldown":
                    reason = f"热榜连接测试操作过于频繁（每 {TEST_COOLDOWN_SECONDS} 秒最多一次）"
                else:
                    reason = "正在等待同站请求间隔，请稍后重试"
            else:
                wait = _hotlist_manual_wait(session, website_id, probe, at)
                if wait["reason"] == "server_retry_after":
                    code_hint = wait["site_limit_code"]
                    reason = (
                        f"来源要求稍后再试（{code_hint}），热榜连接测试也需等待"
                        if code_hint and code_hint != "server_retry_after"
                        else "来源要求稍后再试，热榜连接测试也需等待"
                    )
                elif (
                    probe
                    and probe.status == "failure"
                    and probe.code
                    and probe.next_attempt_at
                    > (probe.finished_at if probe.finished_at is not None else probe.started_at)
                    + TEST_COOLDOWN_SECONDS
                ):
                    reason = f"来源要求稍后再试（{probe.code}），热榜连接测试也需等待"
            raise ProbeConflict(f"{reason}；约 {math.ceil(delay)} 秒后可再次测试。", delay)
        hotlist_id, effective_id = resolve_hotlist_engine(session, website_id)
        engine_snap = snapshot_engine(session, effective_id)
        if not engine_snap.available:
            raise ProbeConflict(
                f"当前热榜实际采集引擎（{ENGINE_LABELS.get(effective_id, effective_id)}）不可用"
                f"（{engine_snap.blocked_reason or '未配置'}），请先到系统设置 → 采集引擎检查。"
            )
        rt = get_hotlist_runtime_state(session, website_id)
        current_gen = int(rt.state_generation or 1)
        if probe is None:
            probe = HotlistProbe(website_id=website_id, period=period)
            session.add(probe)
        cooldown = TEST_COOLDOWN_SECONDS
        probe.started_at, probe.finished_at = at, None
        probe.next_attempt_at = at + cooldown
        probe.status, probe.code, probe.item_count = "unknown", "check_not_completed", None
        probe.engine_id = engine_snap.engine_id
        probe.configured_engine_id = hotlist_id
        probe.data_format = source.format
        probe.duration_ms = probe.connect_ms = probe.page_ms = probe.http_status = None
        probe.state_generation = current_gen
        return source, hotlist_id, engine_snap, current_gen


def finish(
    engine,
    website_id: str,
    period: str,
    at: float,
    *,
    count: int | None = None,
    error: SourceFailure | None = None,
    metrics: dict | None = None,
    expected_generation: int | None = None,
    expected_engine_id: str | None = None,
    hotlist_engine_setting: str | None = None,
) -> dict:
    source = HOTLIST_SOURCES[website_id]
    with write_session(engine) as session:
        rt = session.get(HotlistRuntimeState, website_id)
        current_gen = int(rt.state_generation or 1) if rt is not None else 1
        hotlist_id, effective_id = resolve_hotlist_engine(session, website_id)
        snap = snapshot_engine(session, effective_id)
        probe = session.get(HotlistProbe, (website_id, period))
        installed_now = session.get(WebsiteInstallation, website_id) is not None
        stale = (
            not installed_now
            or probe is None
            or (expected_generation is not None and current_gen != expected_generation)
            or (expected_engine_id is not None and effective_id != expected_engine_id)
        )
        if stale:
            used_engine = (
                (error.engine if error and error.engine else None)
                or (metrics.get("engine_id") if metrics else None)
                or expected_engine_id
                or ENGINE_HTTPX
            )
            http_status = (
                error.http_status
                if error is not None
                else (metrics.get("http_status") if metrics else None)
            )
            status_str = "failure" if error else "success"
            code_str = error.code if error else None
            setting = hotlist_engine_setting or hotlist_id
            return {
                "website_id": website_id,
                "period": period,
                "period_label": _period_label(period),
                "started_at": at,
                "finished_at": at,
                "next_attempt_at": at,
                "status": status_str,
                "code": code_str,
                "item_count": None if error else count,
                "engine_id": used_engine,
                "engine_label": ENGINE_LABELS.get(used_engine, used_engine),
                "configured_engine_id": effective_id,
                "configured_engine_label": ENGINE_LABELS.get(effective_id, effective_id),
                "hotlist_engine_setting": setting,
                "follows_rss": setting == HOTLIST_ENGINE_FOLLOW,
                "external_service_status": classify_external_service_status(
                    used_engine, status=status_str, code=code_str, http_status=http_status
                ),
                "data_format": source.format,
                "source_url": source.endpoints[period],
                "source_label": f"{source.provider} · {_period_label(period)}榜",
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
                "current_generation": current_gen,
                "is_current_cycle": False,
                "wait_reason": None,
                "wait_label": None,
                "wait_code": None,
                "site_limit_until": None,
                "site_limit_reason": None,
                "site_limit_label": None,
            }
        linuxdo = website_id == "linuxdo"
        probe.finished_at = at
        probe.next_attempt_at = max(probe.next_attempt_at, at + TEST_COOLDOWN_SECONDS)
        if expected_generation is not None:
            probe.state_generation = expected_generation
        if metrics:
            probe.engine_id = metrics.get("engine_id") or probe.engine_id or ENGINE_HTTPX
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
                until = record_hotlist_retry_after(
                    session, website_id, error.retry_after, at=at, code=error.code
                )
                probe.next_attempt_at = max(probe.next_attempt_at, until)
            if linuxdo:
                probe.next_attempt_at = max(
                    probe.next_attempt_at, request_state(session, "linuxdo", at, manual=True)[0]
                )
        else:
            probe.status, probe.code, probe.item_count = "success", None, count
        wait = (
            _linuxdo_manual_wait(session, probe, at)
            if linuxdo
            else _hotlist_manual_wait(session, website_id, probe, at)
        )
        return hotlist_probe_view(
            probe,
            website_id=website_id,
            period=period,
            configured_hotlist_engine_id=hotlist_id,
            effective_configured_engine_id=effective_id,
            runtime_state=rt,
            engine_available=snap.available,
            wait=wait,
        )


def finish_deferred(
    engine,
    website_id: str,
    period: str,
    at: float,
    error: SourceDeferred,
    *,
    engine_id: str | None = None,
    duration_ms: int | None = None,
    expected_generation: int | None = None,
    expected_engine_id: str | None = None,
) -> dict:
    source = HOTLIST_SOURCES[website_id]
    with write_session(engine) as session:
        rt = session.get(HotlistRuntimeState, website_id)
        current_gen = int(rt.state_generation or 1) if rt is not None else 1
        hotlist_id, effective_id = resolve_hotlist_engine(session, website_id)
        snap = snapshot_engine(session, effective_id)
        probe = session.get(HotlistProbe, (website_id, period))
        installed_now = session.get(WebsiteInstallation, website_id) is not None
        stale = (
            not installed_now
            or probe is None
            or (expected_generation is not None and current_gen != expected_generation)
            or (expected_engine_id is not None and effective_id != expected_engine_id)
        )
        if stale:
            used_engine = engine_id or expected_engine_id or ENGINE_HTTPX
            return {
                "website_id": website_id,
                "period": period,
                "period_label": _period_label(period),
                "started_at": at,
                "finished_at": at,
                "next_attempt_at": error.next_attempt_at,
                "status": "deferred",
                "code": error.code,
                "item_count": None,
                "engine_id": used_engine,
                "engine_label": ENGINE_LABELS.get(used_engine, used_engine),
                "configured_engine_id": effective_id,
                "configured_engine_label": ENGINE_LABELS.get(effective_id, effective_id),
                "hotlist_engine_setting": hotlist_id,
                "follows_rss": hotlist_id == HOTLIST_ENGINE_FOLLOW,
                "external_service_status": classify_external_service_status(
                    used_engine, status="deferred", code=error.code
                ),
                "data_format": source.format,
                "source_url": source.endpoints[period],
                "source_label": f"{source.provider} · {_period_label(period)}榜",
                "duration_ms": duration_ms,
                "connect_ms": None,
                "page_ms": None,
                "http_status": None,
                "state_generation": expected_generation,
                "current_generation": current_gen,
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
        wait = _hotlist_manual_wait(session, website_id, probe, at)
        probe.next_attempt_at = max(probe.next_attempt_at, wait["until"])
        return hotlist_probe_view(
            probe,
            website_id=website_id,
            period=period,
            configured_hotlist_engine_id=hotlist_id,
            effective_configured_engine_id=effective_id,
            runtime_state=rt,
            engine_available=snap.available,
            wait=wait,
        )


async def check_hotlist(
    hotlists, website_id: str, period: str | None = None, *, engine=None
) -> dict:
    """Test hotlist fetch + parse using the exact formal pipeline without touching formal cache."""
    db_engine = engine if engine is not None else hotlists.engine
    if db_engine is None:
        raise ProbeConflict("热榜数据库未就绪。")
    source = HOTLIST_SOURCES.get(website_id)
    if source is None:
        raise ProbeConflict("该网站未提供社区热榜。")
    target_period = period or source.default_period
    if target_period not in source.endpoints:
        raise ValueError("不支持的热榜周期。")

    locks = getattr(hotlists, "_probe_locks", None)
    if locks is None:
        locks = {}
        hotlists._probe_locks = locks
    lock = locks.setdefault((website_id, target_period), asyncio.Lock())
    if lock.locked():
        raise ProbeConflict("该热榜正在测试中，请稍后重试。")

    async with lock:
        source, hotlist_id, engine_snap, expected_gen = await database_call(
            reserve, db_engine, website_id, target_period, hotlists.clock()
        )

        def _still_current_session(session: Session) -> bool:
            return hotlist_cycle_matches(
                session,
                website_id,
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
                require_installed=True,
            )

        try:
            result = await hotlists._fetch(
                source,
                target_period,
                engine_snap,
                manual=True,
                purpose="probe",
                is_current=_still_current_session,
            )
            try:
                snapshot = await asyncio.to_thread(source.parse, result.body, hotlists.clock())
            except json.JSONDecodeError:
                raise SourceFailure(
                    "invalid_json",
                    engine=result.engine,
                    http_status=result.status_code,
                    duration_ms=result.duration_ms,
                    connect_ms=result.connect_ms,
                    page_ms=result.page_ms,
                ) from None
            except ValueError:
                raise SourceFailure(
                    "invalid_snapshot",
                    engine=result.engine,
                    http_status=result.status_code,
                    duration_ms=result.duration_ms,
                    connect_ms=result.connect_ms,
                    page_ms=result.page_ms,
                ) from None
            except SourceFailure as error:
                raise SourceFailure(
                    error.code,
                    retry_after=error.retry_after,
                    engine=result.engine,
                    http_status=result.status_code,
                    duration_ms=result.duration_ms,
                    connect_ms=result.connect_ms,
                    page_ms=result.page_ms,
                ) from None
            metrics = {
                "engine_id": result.engine,
                "duration_ms": result.duration_ms,
                "connect_ms": result.connect_ms,
                "page_ms": result.page_ms,
                "http_status": result.status_code,
            }
            return await database_call(
                finish,
                db_engine,
                website_id,
                target_period,
                hotlists.clock(),
                count=len(snapshot["items"]),
                metrics=metrics,
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
                hotlist_engine_setting=hotlist_id,
            )
        except SourceDeferred as error:
            return await database_call(
                finish_deferred,
                db_engine,
                website_id,
                target_period,
                hotlists.clock(),
                error,
                engine_id=engine_snap.engine_id,
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
            )
        except SourceFailure as error:
            if error.code == "browser_busy":
                now = hotlists.clock()
                return await database_call(
                    finish_deferred,
                    db_engine,
                    website_id,
                    target_period,
                    now,
                    SourceDeferred(now + 5, "browser_busy"),
                    engine_id=error.engine or engine_snap.engine_id,
                    duration_ms=error.duration_ms,
                    expected_generation=expected_gen,
                    expected_engine_id=engine_snap.engine_id,
                )
            return await database_call(
                finish,
                db_engine,
                website_id,
                target_period,
                hotlists.clock(),
                error=error,
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
                hotlist_engine_setting=hotlist_id,
            )
        except TimeoutError:
            code = "timeout" if engine_snap.engine_id == ENGINE_HTTPX else "page_load_timeout"
            return await database_call(
                finish,
                db_engine,
                website_id,
                target_period,
                hotlists.clock(),
                error=SourceFailure(code, engine=engine_snap.engine_id),
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
                hotlist_engine_setting=hotlist_id,
            )
        except httpx.HTTPError:
            return await database_call(
                finish,
                db_engine,
                website_id,
                target_period,
                hotlists.clock(),
                error=SourceFailure("transport_error", engine=engine_snap.engine_id),
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
                hotlist_engine_setting=hotlist_id,
            )
