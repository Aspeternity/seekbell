"""Admin endpoints for collection engine configuration and live connectivity tests."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from seekbell.api.auth import require_admin
from seekbell.api.management import Input
from seekbell.collectors.base import (
    ENGINE_CLOAKBROWSER,
    EngineCheckResult,
    ExternalEngineId,
    installed_package_version,
    validate_engine_config,
)
from seekbell.db.transactions import database_call
from seekbell.services.collectors import (
    CollectorConflict,
    EngineInUse,
    format_engine_in_use_detail,
    get_engine_state,
    list_engines,
    record_engine_check,
    update_engine,
)

router = APIRouter(prefix="/api/manage/collectors", dependencies=[Depends(require_admin)])


class CollectorEngineUpdate(Input):
    enabled: bool
    config: dict[str, Any] = Field(default_factory=dict)
    revision: int = Field(ge=1)
    confirm_disable: bool = False


class CollectorTestInput(Input):
    config: dict[str, Any] | None = None


def _serialize_check(engine_id: str, result: EngineCheckResult) -> dict[str, Any]:
    client_ver = installed_package_version(
        "playwright" if engine_id == ENGINE_CLOAKBROWSER else "httpx"
    )
    return {
        "status": result.status,
        "checked_at": result.checked_at,
        "duration_ms": result.duration_ms,
        "error_code": result.error_code,
        "service_version": result.service_version,
        "browser_version": result.browser_version,
        "client_version": client_ver,
        "geoip_requested": result.geoip_requested,
        "geoip_status": result.geoip_status,
        "actual_timezone": result.actual_timezone,
        "actual_locale": result.actual_locale,
        "idle_timeout": result.idle_timeout,
        "shared_browser_running": result.shared_browser_running,
        "config_changed": False,
    }


@router.get("")
def get_collectors(request: Request):
    return list_engines(request.app.state.engine)


@router.put("/{engine_id}")
def save_collector(engine_id: ExternalEngineId, values: CollectorEngineUpdate, request: Request):
    try:
        updated = update_engine(
            request.app.state.engine,
            engine_id,
            enabled=values.enabled,
            config=values.config,
            revision=values.revision,
            confirm_disable=values.confirm_disable,
        )
    except EngineInUse as error:
        return JSONResponse(
            {
                "detail": format_engine_in_use_detail(error.references),
                "code": "engine_in_use",
                "references": error.references,
            },
            status_code=409,
        )
    except CollectorConflict as error:
        raise HTTPException(409, str(error)) from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None

    hotlists = getattr(request.app.state, "hotlists", None)
    if hotlists is not None:
        hotlists.wake(nudge=True)

    snapshot = list_engines(request.app.state.engine)
    return {"engine": updated, "components": snapshot["components"]}


@router.post("/{engine_id}/test")
async def test_collector(
    engine_id: ExternalEngineId,
    request: Request,
    values: CollectorTestInput | None = None,
):
    manager = request.app.state.engine_manager
    lock = manager.check_lock(engine_id)
    if lock.locked():
        raise HTTPException(429, "该采集引擎正在执行连接测试，请稍候重试。")

    async with lock:
        _, saved_config, saved_revision = await database_call(
            get_engine_state, request.app.state.engine, engine_id
        )
        raw_config = (
            values.config if values is not None and values.config is not None else saved_config
        )
        try:
            validated = validate_engine_config(engine_id, raw_config, enabled=True)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

        matches_saved = validated == saved_config
        result = await manager.check(engine_id, validated)

        if matches_saved:
            updated = await database_call(
                record_engine_check,
                request.app.state.engine,
                engine_id,
                result,
                expected_revision=saved_revision,
            )
            if updated is not None:
                snapshot = await database_call(list_engines, request.app.state.engine)
                return {
                    "result": _serialize_check(engine_id, result),
                    "persisted": True,
                    "engine": updated,
                    "components": snapshot["components"],
                }

        return {
            "result": _serialize_check(engine_id, result),
            "persisted": False,
            "engine": None,
            "components": None,
        }
