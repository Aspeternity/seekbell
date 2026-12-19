import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from seekbell.api.auth import require_admin
from seekbell.api.history import Paging
from seekbell.collectors.base import ENGINE_HTTPX, EngineId, HotlistEngineId
from seekbell.db.models import (
    HotlistProbe,
    HotlistRuntimeState,
    NotificationTarget,
    OverviewPreferences,
    Post,
    Source,
    SourceProbe,
    SourceRun,
    SourceState,
    SystemState,
    Task,
    TaskVersion,
    Website,
    WebsiteEngineSettings,
    WebsiteInstallation,
    WorkspacePreferences,
)
from seekbell.db.transactions import database_call, write_session
from seekbell.domain.posts import PostFields
from seekbell.domain.rules import Rule, evaluate
from seekbell.services import operations
from seekbell.services.collectors import (
    engine_summaries,
    resolve_hotlist_engine,
    save_website_engines,
    website_engine_settings,
    website_engine_status,
)
from seekbell.services.configuration import Configuration, TargetDeleteChanged, TargetInUse
from seekbell.services.hotlist_probe import check_hotlist, get_hotlist_probe
from seekbell.services.hotlist_settings import configuration as hotlist_configuration
from seekbell.services.hotlist_settings import validate_settings as validate_hotlist_settings
from seekbell.services.request_budget import request_state
from seekbell.services.rule_trial import trial_history
from seekbell.services.rule_values import normalized_rule
from seekbell.services.runtime import status as runtime_status
from seekbell.services.runtime_state import reset_hotlist_cycle, reset_source_cycle
from seekbell.services.source_probe import ProbeConflict, get_probe
from seekbell.services.website_removal import (
    WebsiteRemovalConflict,
    remove_preview,
    remove_website_data,
)
from seekbell.sites.categories import NODESEEK_ALIASES, category_options
from seekbell.sites.hotlists import HOTLIST_SOURCES
from seekbell.sites.registry import BUILTIN_ADAPTERS, WebsiteId, validate_rule_capabilities

router = APIRouter(prefix="/api/manage", dependencies=[Depends(require_admin)])


def config(request):
    return Configuration(request.app.state.engine, request.app.state.vault)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class WebsiteInput(Input):
    adapter_id: WebsiteId


class HotlistSettingsInput(Input):
    mode: Literal["recommended", "custom"]
    intervals: dict[str, int] = Field(default_factory=dict, max_length=16)
    engine_id: HotlistEngineId | None = None


class WebsiteUpdate(Input):
    enabled: bool
    interval: int = Field(ge=10, le=3600)
    engine_id: EngineId | None = None
    hotlist: HotlistSettingsInput | None = None


class WebsiteRemoveInput(Input):
    delete_data: bool = False
    confirmation: str | None = Field(default=None, min_length=16, max_length=128)


class WebsiteSelection(Input):
    website_ids: list[WebsiteId] | None = Field(default=None, min_length=1, max_length=64)
    website_id: WebsiteId | None = None

    @model_validator(mode="after")
    def validate_selection(self):
        if (self.website_ids is None) == (self.website_id is None):
            raise ValueError("Select websites using website_ids or legacy website_id")
        if self.website_ids and len(set(self.website_ids)) != len(self.website_ids):
            raise ValueError("Duplicate websites")
        return self

    @property
    def selected_websites(self):
        return self.website_ids if self.website_ids is not None else [self.website_id]


class TaskInput(WebsiteSelection):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=160)
    enabled: bool = True
    rule: Rule
    target_ids: list[str] = Field(min_length=1, max_length=64)


class TargetInput(Input):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["telegram", "bark", "smtp", "webhook"]
    enabled: bool = True
    config: dict


class RuleTest(Input):
    rule: Rule
    post: PostFields
    website_id: WebsiteId | None = None


def installed(session, website_id):
    if session.get(WebsiteInstallation, website_id) is None:
        raise HTTPException(409, "请先添加该内置网站。")


def websites(session):
    result = []
    for installation in session.scalars(
        select(WebsiteInstallation).order_by(
            WebsiteInstallation.position, WebsiteInstallation.website_id
        )
    ):
        website = session.get(Website, installation.website_id)
        source = session.scalar(select(Source).where(Source.website_id == website.id))
        state = session.get(SourceState, source.id)
        eng = website_engine_status(session, website.id)
        hotlist_cfg = hotlist_configuration(website.id, installation.hotlist_settings)
        if hotlist_cfg is not None:
            hotlist_cfg = {
                **hotlist_cfg,
                "engine_id": eng["hotlist_engine_id"],
                "effective_engine_id": eng["effective_hotlist_engine_id"],
                "engine_available": eng["hotlist_available"],
                "engine_status": eng["hotlist_status_code"],
            }
        enabled = website.enabled and source.enabled
        pending_verify = bool(
            state.state_reset_at is not None
            and state.failures == 0
            and state.last_error_code is None
            and (state.last_attempt_at is None or state.last_attempt_at < state.state_reset_at)
        )
        now = time.time()
        result.append(
            {
                "id": website.id,
                "adapterId": website.id,
                "categoryOptions": category_options(
                    website.id,
                    session.scalars(
                        select(Post.category)
                        .where(Post.website_id == website.id, Post.category.is_not(None))
                        .distinct()
                        .order_by(Post.category)
                        .limit(100)
                    ),
                ),
                "enabled": enabled,
                "interval": source.interval_seconds,
                "engine_id": eng["rss_engine_id"],
                "engine_available": eng["rss_available"],
                "engine_status": eng["rss_status_code"],
                "hotlist": hotlist_cfg,
                "failures": int(state.failures or 0),
                "pending_verify": pending_verify and enabled and eng["rss_available"],
                "health": "error"
                if (
                    (enabled and not eng["rss_available"])
                    or (
                        not pending_verify
                        and (state.last_error_code or request_state(session, website.id, now)[1])
                    )
                )
                else "pending"
                if pending_verify
                else "healthy"
                if state.last_success_at
                else "pending",
                "lastSuccess": state.last_success_at,
            }
        )
    return result


def tasks(session):
    result = []
    for task in session.scalars(
        select(Task).where(Task.deleted_at.is_(None)).order_by(Task.created_at, Task.id)
    ):
        version = session.get(TaskVersion, (task.id, task.current_version))
        result.append(
            {
                "id": task.id,
                "website_id": version.website_ids[0],
                "website_ids": version.website_ids,
                "name": version.name,
                "description": version.description,
                "enabled": task.enabled,
                "rule": version.rule,
                "target_ids": version.target_ids,
                "version": version.version,
            }
        )
    return result


@router.get("/workspace")
def workspace(request: Request):
    engine = request.app.state.engine
    with Session(engine) as session:
        preferences = session.get(WorkspacePreferences, 1)
        target_ids = list(
            session.scalars(
                select(NotificationTarget.id).where(
                    NotificationTarget.kind != "mock", NotificationTarget.deleted_at.is_(None)
                )
            )
        )
        result = {
            "websites": websites(session),
            "collectors": engine_summaries(session),
            "tasks": tasks(session),
            "settings": {
                "workspaceName": preferences.name,
                "workspaceDescription": preferences.description,
                "timezone": preferences.timezone,
                "overviewModules": session.get(OverviewPreferences, 1).modules,
            },
        }
    result["targets"] = [config(request).get_target(key) for key in target_ids]
    result["runtime"] = runtime_status(request)
    result["runtime_active"] = result["runtime"]["active"]
    return result


@router.post("/websites", status_code=201)
def add_website(values: WebsiteInput, request: Request):
    now = time.time()
    new_hotlist_gen = None
    with write_session(request.app.state.engine) as session:
        if session.get(WebsiteInstallation, values.adapter_id):
            raise HTTPException(409, "该网站已添加。")
        website = session.get(Website, values.adapter_id)
        source = session.scalar(select(Source).where(Source.website_id == website.id))
        website.enabled = False
        source.enabled = False
        state = session.get(SourceState, source.id)
        state.needs_baseline = True
        position = (session.scalar(select(func.max(WebsiteInstallation.position))) or 0) + 1
        session.add(WebsiteInstallation(website_id=values.adapter_id, position=position))
        if session.get(WebsiteEngineSettings, values.adapter_id) is None:
            session.add(
                WebsiteEngineSettings(
                    website_id=values.adapter_id,
                    rss_engine_id=ENGINE_HTTPX,
                    hotlist_engine_id=ENGINE_HTTPX,
                )
            )
        # M02: If this site had prior runtime state/faults/probes (for example, removed in
        # RC.1 before 0025 existed), start a clean runtime cycle and archive any legacy fault.
        sys_state = session.get(SystemState, "source:" + source.id)
        hl_rt = session.get(HotlistRuntimeState, values.adapter_id)
        has_legacy_source_state = bool(
            (state.failures or 0) > 0
            or state.last_error_code is not None
            or state.last_attempt_at is not None
            or state.state_reset_at is not None
            or session.get(SourceProbe, source.id) is not None
            or (sys_state is not None and sys_state.fault)
            or session.scalar(select(SourceRun.id).where(SourceRun.source_id == source.id).limit(1))
            is not None
        )
        if has_legacy_source_state:
            reset_source_cycle(
                session,
                values.adapter_id,
                reason="website_removed",
                at=now,
                mark_baseline=True,
            )
        has_legacy_hotlist_state = values.adapter_id in HOTLIST_SOURCES and bool(
            has_legacy_source_state
            or (hl_rt is not None and hl_rt.state_reset_at is not None)
            or session.scalar(
                select(HotlistProbe.period)
                .where(HotlistProbe.website_id == values.adapter_id)
                .limit(1)
            )
            is not None
        )
        if has_legacy_hotlist_state:
            hl_res = reset_hotlist_cycle(
                session, values.adapter_id, reason="website_removed", at=now
            )
            new_hotlist_gen = hl_res["state_generation"]
    if new_hotlist_gen is not None:
        hotlists = getattr(request.app.state, "hotlists", None)
        if hotlists is not None:
            hotlists.reset_site(
                values.adapter_id,
                state_generation=new_hotlist_gen,
                clear_cache=False,
                nudge=False,
            )
    return {"id": values.adapter_id}


@router.put("/websites/{key}")
def update_website(key: str, values: WebsiteUpdate, request: Request):
    wake_hotlists = False
    rss_switched = False
    hotlist_switched = False
    new_hotlist_gen = None
    now = time.time()
    with write_session(request.app.state.engine) as session:
        installed(session, key)
        adapter = BUILTIN_ADAPTERS.get(key)
        if adapter is None or values.interval < adapter.minimum_interval:
            raise HTTPException(422, "采集间隔小于该网站支持的最小值。")
        website = session.get(Website, key)
        source = session.scalar(select(Source).where(Source.website_id == key))
        old_rss_engine, _ = website_engine_settings(session, key)
        _, old_effective_hotlist = resolve_hotlist_engine(session, key)
        hotlist_engine_id = values.hotlist.engine_id if values.hotlist is not None else None
        if values.hotlist is not None:
            try:
                settings = validate_hotlist_settings(
                    key, values.hotlist.mode, values.hotlist.intervals
                )
            except ValueError as error:
                raise HTTPException(422, str(error)) from None
            session.get(WebsiteInstallation, key).hotlist_settings = settings
            wake_hotlists = True
        if values.engine_id is not None or hotlist_engine_id is not None:
            try:
                save_website_engines(
                    session,
                    key,
                    rss_engine_id=values.engine_id,
                    hotlist_engine_id=hotlist_engine_id,
                )
            except ValueError as error:
                raise HTTPException(422, str(error)) from None
            new_rss_engine, _ = website_engine_settings(session, key)
            _, new_effective_hotlist = resolve_hotlist_engine(session, key)
            if new_rss_engine != old_rss_engine:
                reset_source_cycle(session, key, reason="engine_switched", at=now)
                rss_switched = True
            if key in HOTLIST_SOURCES and new_effective_hotlist != old_effective_hotlist:
                hl_reset = reset_hotlist_cycle(session, key, reason="engine_switched", at=now)
                hotlist_switched = True
                new_hotlist_gen = hl_reset["state_generation"]
            wake_hotlists = True
        # A hotlist-only or engine-only edit must not move the monitoring schedule or baseline.
        if not (
            website.enabled == source.enabled == values.enabled
            and source.interval_seconds == values.interval
        ):
            state = session.get(SourceState, source.id)
            if website.enabled and not values.enabled:
                state.needs_baseline = True
            was_enabled = website.enabled and source.enabled
            website.enabled = source.enabled = values.enabled
            source.interval_seconds = values.interval
            if values.enabled:
                if state.failures:
                    earliest = (
                        state.last_attempt_at + values.interval
                        if state.last_attempt_at is not None
                        else now
                    )
                    state.next_attempt_at = max(now, state.next_attempt_at, earliest)
                elif not was_enabled or rss_switched:
                    state.next_attempt_at = now
                elif state.last_attempt_at is not None:
                    state.next_attempt_at = max(now, state.last_attempt_at + values.interval)
    if rss_switched:
        runtime = getattr(request.app.state, "runtime", None)
        sources = getattr(runtime, "sources", None)
        runner = sources.get(key) if isinstance(sources, dict) else None
        if runner is not None and hasattr(runner, "clear_busy"):
            runner.clear_busy()
    if hotlist_switched:
        hotlists = getattr(request.app.state, "hotlists", None)
        if hotlists is not None:
            hotlists.reset_site(
                key, state_generation=new_hotlist_gen, clear_cache=False, nudge=True
            )
    elif wake_hotlists:
        hotlists = getattr(request.app.state, "hotlists", None)
        if hotlists is not None:
            hotlists.wake(nudge=True)
    return {"ok": True}


def _inflight_delivery_ids(request: Request) -> tuple[frozenset[str], frozenset[str]]:
    manual_svc = getattr(request.app.state, "manual_sending", None)
    manual_ids = (
        manual_svc.in_flight_ids()
        if manual_svc is not None and hasattr(manual_svc, "in_flight_ids")
        else frozenset()
    )
    runtime = getattr(request.app.state, "runtime", None)
    alert_worker = getattr(runtime, "alerts", None)
    alert_ids = (
        alert_worker.in_flight_ids()
        if alert_worker is not None and hasattr(alert_worker, "in_flight_ids")
        else frozenset()
    )
    return manual_ids, alert_ids


@router.get("/websites/{key}/remove-preview")
def website_remove_preview(key: WebsiteId, request: Request):
    active_manual_ids, active_alert_ids = _inflight_delivery_ids(request)
    try:
        return remove_preview(
            request.app.state.engine,
            key,
            at=time.time(),
            active_manual_ids=active_manual_ids,
            active_alert_ids=active_alert_ids,
        )
    except WebsiteRemovalConflict as error:
        raise HTTPException(409, str(error)) from None


@router.delete("/websites/{key}")
async def remove_website(
    key: WebsiteId, request: Request, values: WebsiteRemoveInput | None = None
):
    delete_data = bool(values.delete_data) if values is not None else False
    confirmation = values.confirmation if values is not None else None
    active_manual_ids, active_alert_ids = _inflight_delivery_ids(request)
    try:
        result = await database_call(
            remove_website_data,
            request.app.state.engine,
            key,
            delete_data=delete_data,
            confirmation=confirmation,
            at=time.time(),
            active_manual_ids=active_manual_ids,
            active_alert_ids=active_alert_ids,
        )
    except WebsiteRemovalConflict as error:
        raise HTTPException(409, str(error)) from None
    runtime = getattr(request.app.state, "runtime", None)
    sources = getattr(runtime, "sources", None)
    runner = sources.get(key) if isinstance(sources, dict) else None
    if runner is not None and hasattr(runner, "clear_busy"):
        runner.clear_busy()
    hotlists = getattr(request.app.state, "hotlists", None)
    if hotlists is not None:
        await hotlists.reset_site_async(
            key,
            state_generation=result["hotlist_generation"],
            clear_cache=delete_data,
            nudge=True,
        )
    return result


def validate_task(values, request, key=None):
    with Session(request.app.state.engine) as session:
        for website_id in values.selected_websites:
            installed(session, website_id)
            validate_rule_capabilities(website_id, values.rule)
        if key:
            task = session.get(Task, key)
            if task is None or task.deleted_at is not None:
                raise HTTPException(404, "任务不存在。")
        for target_id in values.target_ids:
            target = session.get(NotificationTarget, target_id)
            if (
                target is None
                or target.deleted_at is not None
                or target.kind == "mock"
                or not target.config_ciphertext
            ):
                raise HTTPException(422, "请选择已配置的通知目标。")


@router.post("/tasks", status_code=201)
def create_task(values: TaskInput, request: Request):
    validate_task(values, request)
    key = config(request).create_task(
        values.name,
        values.rule,
        values.target_ids,
        at=time.time(),
        website_ids=values.selected_websites,
        enabled=values.enabled,
        description=values.description,
        managed=True,
    )
    return {"id": key}


@router.put("/tasks/{key}")
def update_task(key: str, values: TaskInput, request: Request):
    validate_task(values, request, key)
    version = config(request).update_task(
        key,
        values.name,
        values.rule,
        values.target_ids,
        at=time.time(),
        enabled=values.enabled,
        description=values.description,
        website_ids=values.selected_websites,
        managed=True,
    )
    return {"version": version}


@router.delete("/tasks/{key}")
def delete_task(key: str, request: Request):
    config(request).delete_task(key, at=time.time())
    return {"ok": True}


@router.post("/targets", status_code=201)
def create_target(values: TargetInput, request: Request):
    key = config(request).create_target(
        values.name, kind=values.kind, enabled=values.enabled, config=values.config
    )
    return {"id": key}


@router.put("/targets/{key}")
def update_target(key: str, values: TargetInput, request: Request):
    configuration = config(request)
    if configuration.get_target(key)["kind"] != values.kind:
        raise HTTPException(409, "已有目标不能更换渠道。")
    configuration.update_target(key, name=values.name, config=values.config, enabled=values.enabled)
    return {"ok": True}


@router.post("/rules/evaluate")
def evaluate_rule(values: RuleTest):
    rule, post = values.rule, values.post
    if rule.site_categories is not None:
        if values.website_id is None or any(
            key not in BUILTIN_ADAPTERS for key in rule.site_categories
        ):
            raise ValueError("Select a supported sample website")
        rule = normalized_rule(rule, list(rule.site_categories))
    if values.website_id:
        validate_rule_capabilities(values.website_id, rule)
        if rule.site_categories is None:
            rule = normalized_rule(rule, [values.website_id])
        if values.website_id == "nodeseek" and post.category:
            post = post.model_copy(
                update={"category": NODESEEK_ALIASES.get(post.category, post.category)}
            )
    return evaluate(rule, post, website_id=values.website_id)


@router.get("/runtime")
def runtime(request: Request):
    return runtime_status(request)


class TargetDeleteInput(Input):
    confirmation: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


@router.get("/targets/{key}/delete-preview")
def target_delete_preview(key: str, request: Request):
    return config(request).target_delete_preview(key)


@router.delete("/targets/{key}")
def delete_target(key: str, request: Request, values: TargetDeleteInput | None = None):
    try:
        config(request).delete_target(
            key, at=time.time(), confirmation=values.confirmation if values else None
        )
    except (TargetInUse, TargetDeleteChanged) as error:
        raise HTTPException(409, str(error)) from None
    return {"ok": True}


class HistoryTrial(WebsiteSelection):
    rule: Rule
    limit: int = Field(default=20, ge=1, le=100, strict=True)


@router.post("/rules/history")
def evaluate_history(values: HistoryTrial, request: Request):
    with Session(request.app.state.engine) as session:
        for website_id in values.selected_websites:
            installed(session, website_id)
            validate_rule_capabilities(website_id, values.rule)
    return trial_history(
        request.app.state.engine, values.selected_websites, values.rule, values.limit
    )


@router.get("/websites/{key}/connection-test")
def connection_result(key: WebsiteId, request: Request):
    with Session(request.app.state.engine) as session:
        installed(session, key)
    try:
        return get_probe(request.app.state.engine, key)
    except ProbeConflict as error:
        raise HTTPException(409, str(error)) from None


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class HotlistConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    period: str | None = Field(default=None, min_length=1, max_length=32)


@router.post("/websites/{key}/connection-test")
async def connection_test(key: WebsiteId, values: ConnectionInput, request: Request):
    try:
        return await request.app.state.runtime.check_source(key)
    except ProbeConflict as error:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
        raise HTTPException(
            429 if error.retry_after else 409, str(error), headers=headers
        ) from None


@router.get("/websites/{key}/hotlist-connection-test")
def hotlist_connection_result(
    key: WebsiteId, request: Request, period: str | None = Query(default=None, max_length=32)
):
    with Session(request.app.state.engine) as session:
        installed(session, key)
    try:
        return get_hotlist_probe(request.app.state.engine, key, period)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except ProbeConflict as error:
        raise HTTPException(409, str(error)) from None


@router.post("/websites/{key}/hotlist-connection-test")
async def hotlist_connection_test(
    key: WebsiteId, request: Request, values: HotlistConnectionInput | None = None
):
    hotlists = getattr(request.app.state, "hotlists", None)
    if hotlists is None:
        raise HTTPException(409, "热榜服务当前不可用。")
    try:
        return await check_hotlist(
            hotlists, key, values.period if values else None, engine=request.app.state.engine
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except ProbeConflict as error:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
        raise HTTPException(
            429 if error.retry_after else 409, str(error), headers=headers
        ) from None


@router.get("/operations/status")
async def operations_status(request: Request):
    state = request.app.state
    # Actor and hotlist state live on the event loop; read them there, then query off it.
    observed, hotlists = state.runtime.observation(), state.hotlists.observation()
    return await database_call(operations.status, state.engine, observed, hotlists, at=time.time())


@router.get("/operations/problems")
def operations_problems(
    request: Request,
    params: Paging,
    kind: Literal["", "source", "delivery", "runtime"] = "",
    days: int = Query(7, ge=1, le=365),
    show_short: bool = False,
):
    return operations.problem_history(
        request.app.state.engine,
        at=time.time(),
        kind=kind,
        days=days,
        show_short=show_short,
        **params,
    )


@router.get("/operations/problems/{key}")
def operations_problem(key: str, request: Request):
    state = request.app.state
    try:
        return operations.problem_detail(
            state.engine, key, state.crash_records.read(), at=time.time()
        )
    except operations.MissingProblem as error:
        raise HTTPException(404, str(error)) from None


@router.post("/operations/sources/{key}/reset")
async def reset_operations_source(key: WebsiteId, request: Request):
    now = time.time()

    def _apply():
        with write_session(request.app.state.engine) as session:
            installed(session, key)
            return reset_source_cycle(session, key, reason="manual_reset", at=now)

    result = await database_call(_apply)
    runtime = getattr(request.app.state, "runtime", None)
    sources = getattr(runtime, "sources", None)
    runner = sources.get(key) if isinstance(sources, dict) else None
    if runner is not None and hasattr(runner, "clear_busy"):
        runner.clear_busy()
    wait = result["wait"]
    return {
        "ok": True,
        "website_id": result["website_id"],
        "source_id": result["source_id"],
        "state_generation": result["state_generation"],
        "reset_at": result["reset_at"],
        "fault_archived": result["fault_archived"],
        "site_cooldown_until": wait["site_limit_until"] or None,
        "site_cooldown_reason": wait["site_limit_reason"],
        "site_cooldown_code": wait["site_limit_code"],
        "site_cooldown_label": operations.WAIT_REASON_LABELS.get(wait["site_limit_reason"]),
    }


@router.post("/operations/targets/{key}/reset")
async def reset_operations_target(key: str, request: Request):
    now = time.time()

    def _apply():
        with write_session(request.app.state.engine) as session:
            return operations.reset_target_fault(session, key, at=now)

    try:
        result = await database_call(_apply)
    except operations.MissingProblem as error:
        raise HTTPException(404, str(error)) from None
    runtime = getattr(request.app.state, "runtime", None)
    worker = getattr(runtime, "worker", None)
    if worker is not None and hasattr(worker, "clear_probe_state"):
        worker.clear_probe_state(key)
    return result


@router.post("/operations/hotlists/{key}/reset")
async def reset_operations_hotlist(key: WebsiteId, request: Request):
    if key not in HOTLIST_SOURCES:
        raise HTTPException(404, "该网站未提供社区热榜。")
    now = time.time()

    def _apply():
        with write_session(request.app.state.engine) as session:
            installed(session, key)
            return reset_hotlist_cycle(session, key, reason="manual_reset", at=now)

    result = await database_call(_apply)
    hotlists = getattr(request.app.state, "hotlists", None)
    if hotlists is not None:
        await hotlists.reset_site_async(
            key,
            state_generation=result["state_generation"],
            clear_cache=False,
            nudge=True,
        )
    wait = result["wait"]
    return {
        "ok": True,
        "website_id": result["website_id"],
        "state_generation": result["state_generation"],
        "reset_at": result["reset_at"],
        "site_cooldown_until": wait["site_limit_until"] or None,
        "site_cooldown_reason": wait["site_limit_reason"],
        "site_cooldown_code": wait["site_limit_code"],
        "site_cooldown_label": operations.WAIT_REASON_LABELS.get(wait["site_limit_reason"]),
    }
