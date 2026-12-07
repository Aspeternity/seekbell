"""Persistent per-site automatic backoff, manual cooldown, and explicit server Retry-After.

Separates local fault/scheduling backoff (engine backoff, site access cooldown, local 429
backoff, request pacing, and uniform 2s manual cooldown) from explicit server Retry-After.
Engine switches, manual resets, and full website removal clear local faults and scheduling
backoff while independently preserving only explicit server Retry-After until it expires.
"""

import asyncio
import inspect
import time
from contextlib import asynccontextmanager

import httpx
from sqlalchemy.orm import Session

from seekbell.collectors.http import timeout_code
from seekbell.db.models import HotlistRuntimeState, WebsiteRequestState
from seekbell.db.transactions import database_call, write_session
from seekbell.domain.errors import SourceDeferred, SourceFailure

REQUEST_GAP = 2
MANUAL_RETRY_GAP = 2
MAX_RETRY_AFTER = 86400

SITE_ACCESS_FAILURES = (
    "access_challenge",
    "http_403",
)
RATE_LIMIT_FAILURES = ("http_429",)
ENGINE_LOCAL_FAILURES = (
    "engine_unreachable",
    "cdp_connect_failed",
    "license_concurrency_limit",
    "engine_response_error",
    "connect_timeout",
    "timeout",
    "page_load_timeout",
    "transport_error",
    "http_500",
    "http_502",
    "http_503",
    "http_504",
)
SITE_FAILURES = (
    *SITE_ACCESS_FAILURES,
    *RATE_LIMIT_FAILURES,
    *ENGINE_LOCAL_FAILURES,
)
# Signals that the origin limits this address as a whole, whichever path was read.
ORIGIN_FAILURES = ("access_challenge", "http_429")

WAIT_REASON_LABELS = {
    "server_retry_after": "服务端 Retry-After",
    "rate_limit": "站点 429 限流",
    "site_cooldown": "站点访问冷却",
    "engine_backoff": "引擎故障退避",
    "manual_cooldown": "手动测试冷却",
    "request_gap": "站点请求间隔",
}


def retry_delay(code, failures):
    if code in ("http_403", "access_challenge"):
        base, maximum = 300, 600
    elif code == "http_429":
        base, maximum = 60, 600
    else:
        base, maximum = 30, 300
    return min(maximum, base * 2 ** min(5, max(0, failures - 1)))


def _sync_summary(row: WebsiteRequestState, now: float) -> None:
    """Keep legacy summary fields (blocked_until, failures, error_code) consistent."""
    row.blocked_until = max(
        row.retry_after_until,
        row.rate_limit_until,
        row.site_cooldown_until,
        row.engine_backoff_until,
    )
    row.failures = max(
        row.rate_limit_failures if row.rate_limit_until > now else 0,
        row.site_cooldown_failures if row.site_cooldown_until > now else 0,
        row.engine_backoff_failures if row.engine_backoff_until > now else 0,
        1 if row.retry_after_until > now else 0,
    )
    if row.blocked_until <= now:
        row.error_code = None
    elif row.rate_limit_until == row.blocked_until and row.rate_limit_until > now:
        row.error_code = "http_429"
    elif row.site_cooldown_until == row.blocked_until and row.site_cooldown_until > now:
        row.error_code = row.site_cooldown_code or "access_challenge"
    elif row.engine_backoff_until == row.blocked_until and row.engine_backoff_until > now:
        row.error_code = row.engine_backoff_code or "source_error"
    elif row.retry_after_until == row.blocked_until and row.retry_after_until > now:
        row.error_code = row.error_code or "server_retry_after"


def _eval_current(check_current, session: Session) -> bool:
    """Evaluate a cycle guard inside the caller's DB transaction when it accepts `session`."""
    if check_current is None:
        return True
    try:
        sig = inspect.signature(check_current)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
        ]
    except (TypeError, ValueError):
        params = []
    if params:
        return bool(check_current(session))
    return bool(check_current())


def _get_or_create_request_state(session: Session, website_id: str) -> WebsiteRequestState:
    row = session.get(WebsiteRequestState, website_id)
    if row is None:
        row = WebsiteRequestState(website_id=website_id)
        session.add(row)
        session.flush()
    return row


def record_retry_after(
    session: Session,
    website_id: str,
    retry_after: float | None,
    *,
    at: float,
    code: str | None = None,
) -> float:
    """Persist an explicit server-returned Retry-After deadline independently per website."""
    if not retry_after or retry_after <= 0:
        return 0.0
    row = _get_or_create_request_state(session, website_id)
    deadline = at + min(MAX_RETRY_AFTER, float(retry_after))
    if deadline > row.retry_after_until:
        row.retry_after_until = deadline
        if code:
            row.error_code = code
    elif code and not row.error_code:
        row.error_code = code
    _sync_summary(row, at)
    return row.retry_after_until


def clear_resolved_retry_after(session: Session, website_id: str, *, at: float) -> None:
    """Clear persisted Retry-After once an automatic request succeeds."""
    row = session.get(WebsiteRequestState, website_id)
    if row is None:
        return
    row.retry_after_until = 0
    _sync_summary(row, at)


def record_hotlist_retry_after(
    session: Session,
    website_id: str,
    retry_after: float | None,
    *,
    at: float,
    code: str | None = None,
) -> float:
    """Persist explicit server Retry-After for a website's hotlist origin.

    LINUX DO hotlists share the `linux.do` origin with RSS (`WebsiteRequestState`); other
    websites whose hotlists use an independent origin (e.g. NodeSeek `api.bimg.eu.org`)
    persist Retry-After on `HotlistRuntimeState` so RSS and hotlist limits stay isolated
    while still surviving restarts, engine switches, manual resets, and website removal.
    """
    if not retry_after or retry_after <= 0:
        return 0.0
    if website_id == "linuxdo":
        return record_retry_after(session, website_id, retry_after, at=at, code=code)
    rt = session.get(HotlistRuntimeState, website_id)
    if rt is None:
        rt = HotlistRuntimeState(website_id=website_id, state_generation=1)
        session.add(rt)
        session.flush()
    deadline = at + min(MAX_RETRY_AFTER, float(retry_after))
    if deadline > rt.retry_after_until:
        rt.retry_after_until = deadline
        if code:
            rt.retry_after_code = code
    elif code and not rt.retry_after_code:
        rt.retry_after_code = code
    return rt.retry_after_until


def clear_resolved_hotlist_retry_after(session: Session, website_id: str, *, at: float) -> None:
    """Clear persisted non-shared hotlist Retry-After once a hotlist fetch succeeds."""
    if website_id == "linuxdo":
        return
    rt = session.get(HotlistRuntimeState, website_id)
    if rt is None:
        return
    rt.retry_after_until = 0
    rt.retry_after_code = None


def request_state_detail(
    session: Session, website_id: str, now: float, *, manual: bool = False, auxiliary: bool = False
):
    """Return structured active wait reason, code and per-category deadlines."""
    empty = {
        "until": 0.0,
        "code": None,
        "reason": None,
        "site_limit_until": 0.0,
        "site_limit_reason": None,
        "site_limit_code": None,
        "retry_after_until": 0.0,
        "rate_limit_until": 0.0,
        "site_cooldown_until": 0.0,
        "engine_backoff_until": 0.0,
        "next_manual_at": 0.0,
        "next_request_at": 0.0,
    }
    # Auxiliary (hotlist) shares WebsiteRequestState only when hotlist and RSS hit the same
    # origin (LINUX DO). Separate hotlist origins (NodeSeek) store explicit Retry-After on
    # HotlistRuntimeState so RSS and hotlist limits stay strictly isolated.
    if auxiliary and website_id != "linuxdo":
        rt = session.get(HotlistRuntimeState, website_id)
        if rt is None or rt.retry_after_until <= now:
            return empty
        code = rt.retry_after_code or "server_retry_after"
        return {
            **empty,
            "until": rt.retry_after_until,
            "code": "server_retry_after",
            "reason": "server_retry_after",
            "site_limit_until": rt.retry_after_until,
            "site_limit_reason": "server_retry_after",
            "site_limit_code": code,
            "retry_after_until": rt.retry_after_until,
        }
    row = session.get(WebsiteRequestState, website_id)
    if row is None:
        return empty

    legacy_rate_limit = row.blocked_until if row.error_code in RATE_LIMIT_FAILURES else 0.0
    legacy_site_cooldown = row.blocked_until if row.error_code in SITE_ACCESS_FAILURES else 0.0
    effective_rate_limit = max(row.rate_limit_until, legacy_rate_limit)
    effective_site_cooldown = max(row.site_cooldown_until, legacy_site_cooldown)

    # Only explicit server-returned Retry-After survives engine switches, manual resets,
    # and full website deletion; local cooldowns/backoffs are cleared on those operations.
    if row.retry_after_until > now:
        site_limit_until = row.retry_after_until
        site_limit_reason = "server_retry_after"
        site_limit_code = row.error_code or "server_retry_after"
    else:
        site_limit_until = 0.0
        site_limit_reason = None
        site_limit_code = None

    if manual:
        # Manual connection tests obey only explicit server Retry-After and uniform 2s
        # local cooldown / same-origin request spacing, never automatic fault backoff.
        until = max(
            row.next_request_at,
            row.next_manual_at,
            row.retry_after_until,
        )
        if until <= now:
            code, reason = None, None
        elif row.retry_after_until == until and row.retry_after_until > now:
            reason = "server_retry_after"
            code = "server_retry_after"
        elif row.next_manual_at == until and row.next_manual_at > now:
            reason = "manual_cooldown"
            code = "manual_cooldown"
        else:
            reason = "request_gap"
            code = "source_cooldown"
    elif auxiliary:
        # Auxiliary (hotlist) requests share origin/site limits (gap, Retry-After, 429,
        # site cooldown) but are isolated from RSS's engine-local failure backoff.
        until = max(
            row.next_request_at,
            row.retry_after_until,
            effective_rate_limit,
            effective_site_cooldown,
        )
        if until <= now:
            code, reason = None, None
        elif row.retry_after_until == until and row.retry_after_until > now:
            reason = "server_retry_after"
            code = (
                "http_429"
                if effective_rate_limit == until
                else row.site_cooldown_code
                if effective_site_cooldown == until and row.site_cooldown_code
                else row.error_code
                if row.error_code in (*RATE_LIMIT_FAILURES, *SITE_ACCESS_FAILURES)
                else "server_retry_after"
            )
        elif effective_rate_limit == until and effective_rate_limit > now:
            reason = "rate_limit"
            code = "http_429"
        elif effective_site_cooldown == until and effective_site_cooldown > now:
            reason = "site_cooldown"
            code = (
                row.site_cooldown_code
                or (row.error_code if row.error_code in SITE_ACCESS_FAILURES else None)
                or "access_challenge"
            )
        else:
            reason = "request_gap"
            code = row.error_code if row.error_code in ORIGIN_FAILURES else None
    else:
        until = max(
            row.next_request_at,
            row.retry_after_until,
            effective_rate_limit,
            effective_site_cooldown,
            row.engine_backoff_until,
            row.blocked_until,
        )
        if until <= now:
            code, reason = None, None
        elif row.retry_after_until == until and row.retry_after_until > now:
            reason = "server_retry_after"
            code = (
                "http_429"
                if effective_rate_limit == until
                else row.site_cooldown_code
                if effective_site_cooldown == until and row.site_cooldown_code
                else row.engine_backoff_code
                if row.engine_backoff_until == until and row.engine_backoff_code
                else row.error_code or "server_retry_after"
            )
        elif effective_rate_limit == until and effective_rate_limit > now:
            reason = "rate_limit"
            code = "http_429"
        elif effective_site_cooldown == until and effective_site_cooldown > now:
            reason = "site_cooldown"
            code = (
                row.site_cooldown_code
                or (row.error_code if row.error_code in SITE_ACCESS_FAILURES else None)
                or "access_challenge"
            )
        elif row.engine_backoff_until == until and row.engine_backoff_until > now:
            reason = "engine_backoff"
            code = row.engine_backoff_code or row.error_code
        elif row.blocked_until == until and row.blocked_until > now:
            code = row.error_code
            reason = (
                "rate_limit"
                if code == "http_429"
                else "site_cooldown"
                if code in SITE_ACCESS_FAILURES
                else "engine_backoff"
            )
        else:
            reason = "request_gap"
            code = row.error_code

    return {
        "until": until,
        "code": code,
        "reason": reason,
        "site_limit_until": site_limit_until,
        "site_limit_reason": site_limit_reason,
        "site_limit_code": site_limit_code,
        "retry_after_until": row.retry_after_until if row.retry_after_until > now else 0.0,
        "rate_limit_until": effective_rate_limit if effective_rate_limit > now else 0.0,
        "site_cooldown_until": (effective_site_cooldown if effective_site_cooldown > now else 0.0),
        "engine_backoff_until": (
            0.0
            if auxiliary or manual
            else (row.engine_backoff_until if row.engine_backoff_until > now else 0.0)
        ),
        "next_manual_at": row.next_manual_at if row.next_manual_at > now else 0.0,
        "next_request_at": row.next_request_at if row.next_request_at > now else 0.0,
    }


def request_state(session, website_id, now, *, manual=False, auxiliary=False):
    detail = request_state_detail(session, website_id, now, manual=manual, auxiliary=auxiliary)
    return detail["until"], detail["code"]


def clear_local_backoff(
    session: Session,
    website_id: str,
    *,
    now: float,
    clear_engine_backoff: bool = True,
    clear_pacing: bool = True,
) -> dict:
    """Clear local fault/scheduling backoff while preserving only explicit server Retry-After."""
    row = session.get(WebsiteRequestState, website_id)
    if row is not None:
        row.site_cooldown_until = 0
        row.site_cooldown_code = None
        row.site_cooldown_engine_id = None
        row.site_cooldown_failures = 0
        row.rate_limit_until = 0
        row.rate_limit_failures = 0
        if clear_engine_backoff:
            row.engine_backoff_until = 0
            row.engine_backoff_engine_id = None
            row.engine_backoff_code = None
            row.engine_backoff_failures = 0
        if clear_pacing:
            row.next_manual_at = 0
            row.next_request_at = 0
        if row.retry_after_until <= now:
            row.retry_after_until = 0
            if not (not clear_engine_backoff and row.engine_backoff_until > now):
                row.error_code = None
        else:
            if not row.error_code or row.error_code in ENGINE_LOCAL_FAILURES:
                row.error_code = "server_retry_after"
        _sync_summary(row, now)
    if website_id != "linuxdo" and not clear_engine_backoff:
        rt = session.get(HotlistRuntimeState, website_id)
        if rt is not None and rt.retry_after_until <= now:
            rt.retry_after_until = 0
            rt.retry_after_code = None
    return request_state_detail(session, website_id, now, auxiliary=not clear_engine_backoff)


def clear_engine_backoff(session: Session, website_id: str, *, now: float) -> dict:
    """Clear local RSS fault and scheduling backoff while preserving explicit Retry-After."""
    return clear_local_backoff(
        session, website_id, now=now, clear_engine_backoff=True, clear_pacing=True
    )


class WebsiteRequestBudget:
    def __init__(self, engine, *, clock=time.time):
        self.engine, self.clock = engine, clock
        self.lock = asyncio.Lock()

    def reserve(self, now, *, manual=False, auxiliary=False, check_current=None):
        with write_session(self.engine) as session:
            if check_current is not None and not _eval_current(check_current, session):
                return now + REQUEST_GAP, "stale_cycle"
            row = session.get(WebsiteRequestState, "linuxdo")
            until, code = request_state(session, "linuxdo", now, manual=manual, auxiliary=auxiliary)
            if until <= now:
                row.next_request_at = now + REQUEST_GAP
                if manual:
                    row.next_manual_at = now + MANUAL_RETRY_GAP
            return until, code

    def failed(self, error, now, *, engine_id=None, origin_only=False, check_current=None):
        with write_session(self.engine) as session:
            stale_cycle = check_current is not None and not _eval_current(check_current, session)
            row = session.get(WebsiteRequestState, "linuxdo")
            actual_engine = engine_id or getattr(error, "engine", None)
            if error.retry_after:
                deadline = now + min(MAX_RETRY_AFTER, error.retry_after)
                if deadline > row.retry_after_until:
                    row.retry_after_until = deadline
                    row.error_code = error.code
            if stale_cycle or origin_only:
                # Obsolete-generation or auxiliary non-origin requests honor only explicit
                # server Retry-After and never pollute local backoff of the active cycle.
                _sync_summary(row, now)
                return
            if error.code in RATE_LIMIT_FAILURES:
                row.rate_limit_failures = min(6, row.rate_limit_failures + 1)
                row.rate_limit_until = max(
                    row.rate_limit_until,
                    now + retry_delay(error.code, row.rate_limit_failures),
                )
                row.error_code = error.code
            elif error.code in SITE_ACCESS_FAILURES:
                row.site_cooldown_failures = min(6, row.site_cooldown_failures + 1)
                row.site_cooldown_until = max(
                    row.site_cooldown_until,
                    now + retry_delay(error.code, row.site_cooldown_failures),
                )
                row.site_cooldown_code = error.code
                row.site_cooldown_engine_id = actual_engine
                row.error_code = error.code
            elif error.code in ENGINE_LOCAL_FAILURES:
                row.engine_backoff_failures = min(6, row.engine_backoff_failures + 1)
                row.engine_backoff_until = max(
                    row.engine_backoff_until,
                    now + retry_delay(error.code, row.engine_backoff_failures),
                )
                row.engine_backoff_code = error.code
                row.engine_backoff_engine_id = actual_engine
                row.error_code = error.code
            _sync_summary(row, now)

    def succeeded(self, *, check_current=None):
        with write_session(self.engine) as session:
            if check_current is not None and not _eval_current(check_current, session):
                return False
            row = session.get(WebsiteRequestState, "linuxdo")
            row.blocked_until, row.failures, row.error_code = 0, 0, None
            row.retry_after_until = 0
            row.engine_backoff_until = 0
            row.engine_backoff_engine_id = None
            row.engine_backoff_code = None
            row.engine_backoff_failures = 0
            row.site_cooldown_until = 0
            row.site_cooldown_code = None
            row.site_cooldown_engine_id = None
            row.site_cooldown_failures = 0
            row.rate_limit_until = 0
            row.rate_limit_failures = 0
            # Successful manual checks still keep their own persisted cooldown.
            return True

    @asynccontextmanager
    async def request(
        self,
        website_id,
        *,
        manual=False,
        auxiliary=False,
        timeout=None,
        timeout_error_code="timeout",
        engine_id=None,
        is_current=None,
    ):
        """Serialize one site request; auxiliary reads share only origin-wide limits.

        An auxiliary read (a hotlist) neither clears the site's backoff on success nor
        extends it for path-local failures such as one feed's 403/5xx or a timeout.
        When `timeout` is supplied, the deadline is enforced inside this single boundary
        so a timed-out fetch records backoff at most once.
        """
        if website_id != "linuxdo":
            if auxiliary:
                now = self.clock()
                until, code = await database_call(self._view_hotlist_retry_after, website_id, now)
                if until > now:
                    raise SourceDeferred(until, code or "server_retry_after")
            try:
                if timeout is None:
                    yield
                else:
                    async with asyncio.timeout(timeout):
                        yield
            except SourceFailure as error:
                if auxiliary and error.retry_after:
                    await database_call(
                        self._record_hotlist_retry_after,
                        website_id,
                        error.retry_after,
                        self.clock(),
                        error.code,
                    )
                raise
            else:
                if auxiliary and not manual:
                    await database_call(self._clear_hotlist_retry_after, website_id, self.clock())
            return
        if self.lock.locked():
            raise SourceDeferred(self.clock() + REQUEST_GAP, "source_busy")
        async with self.lock:
            until, code = await database_call(
                self.reserve,
                self.clock(),
                manual=manual,
                auxiliary=auxiliary,
                check_current=is_current,
            )
            if until > self.clock():
                raise SourceDeferred(until, code or "source_cooldown")
            try:
                if timeout is None:
                    yield
                else:
                    async with asyncio.timeout(timeout):
                        yield
            except (SourceFailure, httpx.HTTPError, TimeoutError) as error:
                if not isinstance(error, SourceFailure):
                    if isinstance(error, httpx.TimeoutException):
                        code = timeout_code(error)
                    elif isinstance(error, TimeoutError):
                        code = timeout_error_code
                    else:
                        code = "transport_error"
                    error = SourceFailure(code, engine=engine_id)
                if error.code in SITE_FAILURES and (
                    not auxiliary or error.code in ORIGIN_FAILURES or error.retry_after
                ):
                    await database_call(
                        self.failed,
                        error,
                        self.clock(),
                        engine_id=engine_id or error.engine,
                        origin_only=auxiliary and error.code not in ORIGIN_FAILURES,
                        check_current=is_current,
                    )
                raise
            else:
                if not auxiliary:
                    await database_call(self.succeeded, check_current=is_current)

    def _view_hotlist_retry_after(self, website_id, now):
        with Session(self.engine) as session:
            return request_state(session, website_id, now, auxiliary=True)

    def _record_hotlist_retry_after(self, website_id, retry_after, now, code):
        with write_session(self.engine) as session:
            record_hotlist_retry_after(session, website_id, retry_after, at=now, code=code)

    def _clear_hotlist_retry_after(self, website_id, now):
        with write_session(self.engine) as session:
            clear_resolved_hotlist_retry_after(session, website_id, at=now)

    def view(self, website_id, *, manual=False, auxiliary=False):
        with Session(self.engine) as session:
            return request_state(
                session, website_id, self.clock(), manual=manual, auxiliary=auxiliary
            )

    def view_detail(self, website_id, *, manual=False, auxiliary=False):
        with Session(self.engine) as session:
            return request_state_detail(
                session, website_id, self.clock(), manual=manual, auxiliary=auxiliary
            )
