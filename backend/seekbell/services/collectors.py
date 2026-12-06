"""Persistence, reference inspection and version facts for collection engines."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from seekbell.collectors.base import (
    ENGINE_CLOAKBROWSER,
    ENGINE_FLARESOLVERR,
    ENGINE_HTTPX,
    ENGINE_IDS,
    ENGINE_LABELS,
    EXTERNAL_ENGINE_IDS,
    HOTLIST_ENGINE_FOLLOW,
    HOTLIST_ENGINE_IDS,
    EngineCheckResult,
    default_engine_config,
    engine_availability,
    installed_package_version,
    validate_engine_config,
)
from seekbell.collectors.manager import EngineSnapshot, snapshot_engine
from seekbell.db.models import CollectorEngine, Website, WebsiteEngineSettings, WebsiteInstallation
from seekbell.db.transactions import write_session
from seekbell.sites.hotlists import HOTLIST_SOURCES


class CollectorConflict(ValueError):
    pass


def format_engine_in_use_detail(references: list[dict[str, Any]]) -> str:
    names = "、".join(_format_reference(ref) for ref in references)
    return (
        f"以下网站配置正在使用该采集引擎：{names}。"
        "禁用后不会自动更改网站配置，受影响的采集将停止直到重新启用或切换引擎。"
    )


class EngineInUse(ValueError):
    def __init__(self, references: list[dict[str, Any]]):
        self.references = references
        super().__init__(format_engine_in_use_detail(references))


def _format_reference(ref: dict[str, Any]) -> str:
    role_labels = []
    if "rss" in ref["roles"]:
        role_labels.append("新帖采集")
    if "hotlist" in ref["roles"]:
        role_labels.append("社区热榜（跟随新帖）" if ref.get("hotlist_follows_rss") else "社区热榜")
    return f"{ref['name']}（{'、'.join(role_labels)}）"


def _capabilities_dict(engine_id: str) -> dict[str, Any]:
    return {
        "formats": ["rss", "json"],
        "geoip": engine_id == ENGINE_CLOAKBROWSER,
        "concurrency_limit": engine_id == ENGINE_CLOAKBROWSER,
    }


def _client_version(engine_id: str) -> str | None:
    if engine_id == ENGINE_CLOAKBROWSER:
        return installed_package_version("playwright")
    return installed_package_version("httpx")


def website_engine_settings(session: Session, website_id: str) -> tuple[str, str]:
    row = session.get(WebsiteEngineSettings, website_id)
    if row is None:
        return ENGINE_HTTPX, ENGINE_HTTPX
    return row.rss_engine_id, row.hotlist_engine_id


def resolve_hotlist_engine(session: Session, website_id: str) -> tuple[str, str]:
    """Return (configured_hotlist_engine_id, effective_engine_id)."""
    rss_id, hotlist_id = website_engine_settings(session, website_id)
    effective = rss_id if hotlist_id == HOTLIST_ENGINE_FOLLOW else hotlist_id
    return hotlist_id, effective


def engine_references(session: Session, engine_id: str) -> list[dict[str, Any]]:
    """Installed websites referencing `engine_id` for new-post RSS or hotlists."""
    refs: list[dict[str, Any]] = []
    for _installation, website in session.execute(
        select(WebsiteInstallation, Website)
        .join(Website, Website.id == WebsiteInstallation.website_id)
        .order_by(WebsiteInstallation.position, Website.id)
    ):
        rss_id, hotlist_id = website_engine_settings(session, website.id)
        effective_hotlist = rss_id if hotlist_id == HOTLIST_ENGINE_FOLLOW else hotlist_id
        roles: list[str] = []
        if rss_id == engine_id:
            roles.append("rss")
        if website.id in HOTLIST_SOURCES and effective_hotlist == engine_id:
            roles.append("hotlist")
        if roles:
            refs.append(
                {
                    "website_id": website.id,
                    "name": website.name,
                    "roles": roles,
                    "hotlist_follows_rss": hotlist_id == HOTLIST_ENGINE_FOLLOW
                    and "hotlist" in roles,
                }
            )
    return refs


def _last_check_view(engine_id: str, row: CollectorEngine) -> dict[str, Any] | None:
    if engine_id == ENGINE_HTTPX:
        ver = installed_package_version("httpx")
        return {
            "status": "ok",
            "checked_at": None,
            "duration_ms": 0,
            "error_code": None,
            "service_version": ver,
            "browser_version": None,
            "client_version": ver,
            "geoip_requested": None,
            "geoip_status": None,
            "actual_timezone": None,
            "actual_locale": None,
            "idle_timeout": None,
            "shared_browser_running": None,
            "config_changed": False,
        }
    if row.last_checked_at is None and not row.last_status:
        return None
    stored = dict(row.last_check_result or {})
    return {
        "status": row.last_status,
        "checked_at": row.last_checked_at,
        "duration_ms": stored.get("duration_ms"),
        "error_code": row.last_error_code,
        "service_version": stored.get("service_version"),
        "browser_version": stored.get("browser_version"),
        "client_version": _client_version(engine_id),
        "geoip_requested": stored.get("geoip_requested"),
        "geoip_status": stored.get("geoip_status"),
        "actual_timezone": stored.get("actual_timezone"),
        "actual_locale": stored.get("actual_locale"),
        "idle_timeout": stored.get("idle_timeout"),
        "shared_browser_running": stored.get("shared_browser_running"),
        "config_changed": bool(stored.get("config_changed", False)),
    }


def engine_view(session: Session, row: CollectorEngine) -> dict[str, Any]:
    config = {**default_engine_config(row.id), **copy.deepcopy(row.config or {})}
    enabled = True if row.id == ENGINE_HTTPX else bool(row.enabled)
    available, status_code, reason = engine_availability(row.id, enabled, config)
    return {
        "id": row.id,
        "label": ENGINE_LABELS.get(row.id, row.id),
        "builtin": row.id == ENGINE_HTTPX,
        "enabled": enabled,
        "available": available,
        "status_code": status_code or "ok",
        "unavailable_reason": reason,
        "capabilities": _capabilities_dict(row.id),
        "config": config,
        "revision": row.revision,
        "client_version": _client_version(row.id),
        "last_check": _last_check_view(row.id, row),
        "references": engine_references(session, row.id),
    }


def engine_summaries(session: Session) -> list[dict[str, Any]]:
    rows = {row.id: row for row in session.scalars(select(CollectorEngine))}
    items = []
    for engine_id in ENGINE_IDS:
        row = rows.get(engine_id)
        if row is None:
            continue
        config = {**default_engine_config(engine_id), **dict(row.config or {})}
        enabled = True if engine_id == ENGINE_HTTPX else bool(row.enabled)
        available, status_code, reason = engine_availability(engine_id, enabled, config)
        items.append(
            {
                "id": engine_id,
                "label": ENGINE_LABELS[engine_id],
                "builtin": engine_id == ENGINE_HTTPX,
                "enabled": enabled,
                "available": available,
                "status_code": status_code or "ok",
                "unavailable_reason": reason,
            }
        )
    return items


def component_versions(session: Session) -> dict[str, Any]:
    """Live runtime + last official service versions (never hardcoded)."""
    cloak = session.get(CollectorEngine, ENGINE_CLOAKBROWSER)
    flare = session.get(CollectorEngine, ENGINE_FLARESOLVERR)
    cloak_meta = dict(cloak.last_check_result or {}) if cloak else {}
    flare_meta = dict(flare.last_check_result or {}) if flare else {}
    return {
        "httpx": {"version": installed_package_version("httpx")},
        "playwright": {"version": installed_package_version("playwright")},
        "cloakbrowser": {
            "service_version": cloak_meta.get("service_version"),
            "chromium_version": cloak_meta.get("browser_version"),
            "checked_at": cloak.last_checked_at if cloak else None,
        },
        "flaresolverr": {
            "service_version": flare_meta.get("service_version"),
            "checked_at": flare.last_checked_at if flare else None,
        },
    }


def list_engines(engine) -> dict[str, Any]:
    with Session(engine) as session:
        rows = {row.id: row for row in session.scalars(select(CollectorEngine))}
        engines = [engine_view(session, rows[eid]) for eid in ENGINE_IDS if eid in rows]
        return {
            "engines": engines,
            "components": component_versions(session),
        }


def get_engine_config(engine, engine_id: str) -> tuple[bool, dict]:
    enabled, config, _ = get_engine_state(engine, engine_id)
    return enabled, config


def get_engine_state(engine, engine_id: str) -> tuple[bool, dict, int]:
    with Session(engine) as session:
        row = session.get(CollectorEngine, engine_id)
        if row is None:
            raise ValueError("不支持的采集引擎。")
        return (
            bool(row.enabled),
            {
                **default_engine_config(engine_id),
                **copy.deepcopy(row.config or {}),
            },
            int(row.revision),
        )


def update_engine(
    engine,
    engine_id: str,
    *,
    enabled: bool,
    config: dict,
    revision: int,
    confirm_disable: bool = False,
) -> dict[str, Any]:
    if engine_id not in EXTERNAL_ENGINE_IDS:
        raise ValueError("内置采集引擎不可修改。")
    validated = validate_engine_config(engine_id, config, enabled=enabled)
    with write_session(engine) as session:
        row = session.get(CollectorEngine, engine_id)
        if row is None:
            raise ValueError("不支持的采集引擎。")
        if row.revision != revision:
            raise CollectorConflict("采集引擎配置已在其他页面改变，请重新读取后保存。")
        if row.enabled and not enabled:
            refs = engine_references(session, engine_id)
            if refs and not confirm_disable:
                raise EngineInUse(refs)
        old_config = {**default_engine_config(engine_id), **dict(row.config or {})}
        changed = (bool(row.enabled) != enabled) or (old_config != validated)
        if changed:
            connection_changed = (
                engine_id == ENGINE_CLOAKBROWSER
                and (
                    old_config.get("cdp_url") != validated.get("cdp_url")
                    or old_config.get("geoip") != validated.get("geoip")
                )
            ) or (
                engine_id == ENGINE_FLARESOLVERR and old_config.get("url") != validated.get("url")
            )
            row.enabled = enabled
            row.config = validated
            row.revision += 1
            if connection_changed and row.last_check_result:
                row.last_check_result = {**dict(row.last_check_result), "config_changed": True}
        session.flush()
        return engine_view(session, row)


def record_engine_check(
    engine,
    engine_id: str,
    result: EngineCheckResult,
    *,
    expected_revision: int | None = None,
) -> dict[str, Any] | None:
    if engine_id not in EXTERNAL_ENGINE_IDS:
        raise ValueError("不支持的采集引擎。")
    with write_session(engine) as session:
        row = session.get(CollectorEngine, engine_id)
        if row is None:
            raise ValueError("不支持的采集引擎。")
        if expected_revision is not None and row.revision != expected_revision:
            return None
        row.last_checked_at = result.checked_at
        row.last_status = result.status
        row.last_error_code = result.error_code
        row.last_check_result = {
            "duration_ms": result.duration_ms,
            "service_version": result.service_version,
            "browser_version": result.browser_version,
            "geoip_requested": result.geoip_requested,
            "geoip_status": result.geoip_status,
            "actual_timezone": result.actual_timezone,
            "actual_locale": result.actual_locale,
            "idle_timeout": result.idle_timeout,
            "shared_browser_running": result.shared_browser_running,
            "config_changed": False,
        }
        session.flush()
        return engine_view(session, row)


def website_engine_status(session: Session, website_id: str) -> dict[str, Any]:
    rss_id, hotlist_id = website_engine_settings(session, website_id)
    effective_hotlist_id = rss_id if hotlist_id == HOTLIST_ENGINE_FOLLOW else hotlist_id
    rss_snap = snapshot_engine(session, rss_id)
    hotlist_snap = snapshot_engine(session, effective_hotlist_id)
    return {
        "rss_engine_id": rss_id,
        "rss_available": rss_snap.available,
        "rss_status_code": rss_snap.blocked_code or "ok",
        "hotlist_engine_id": hotlist_id,
        "effective_hotlist_engine_id": effective_hotlist_id,
        "hotlist_available": hotlist_snap.available,
        "hotlist_status_code": hotlist_snap.blocked_code or "ok",
    }


def save_website_engines(
    session: Session,
    website_id: str,
    *,
    rss_engine_id: str | None = None,
    hotlist_engine_id: str | None = None,
) -> None:
    """Validate and update per-website engine selection without resetting baselines or backoff."""
    row = session.get(WebsiteEngineSettings, website_id)
    if row is None:
        row = WebsiteEngineSettings(
            website_id=website_id,
            rss_engine_id=ENGINE_HTTPX,
            hotlist_engine_id=ENGINE_HTTPX,
        )
        session.add(row)
        session.flush()

    next_rss = row.rss_engine_id if rss_engine_id is None else rss_engine_id
    next_hotlist = row.hotlist_engine_id if hotlist_engine_id is None else hotlist_engine_id

    if next_rss not in ENGINE_IDS:
        raise ValueError("不支持的新帖采集引擎。")
    if next_hotlist not in HOTLIST_ENGINE_IDS:
        raise ValueError("不支持的热榜采集引擎。")

    if rss_engine_id is not None and rss_engine_id != row.rss_engine_id:
        snap: EngineSnapshot = snapshot_engine(session, rss_engine_id)
        if not snap.available:
            raise ValueError(
                f"所选采集引擎不可用（{snap.blocked_reason or '未配置'}），"
                "请先在系统设置 → 采集引擎中启用并完成配置。"
            )

    if hotlist_engine_id is not None and hotlist_engine_id != row.hotlist_engine_id:
        effective = next_rss if hotlist_engine_id == HOTLIST_ENGINE_FOLLOW else hotlist_engine_id
        snap = snapshot_engine(session, effective)
        if not snap.available:
            raise ValueError(
                f"所选热榜采集引擎不可用（{snap.blocked_reason or '未配置'}），"
                "请先在系统设置 → 采集引擎中启用并完成配置。"
            )

    row.rss_engine_id = next_rss
    row.hotlist_engine_id = next_hotlist
