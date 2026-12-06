"""Persistent per-site automatic backoff and bounded manual connection checks.

Separates normal request pacing, manual test cooldown, engine-local fault backoff,
site-level access cooldown, HTTP 429 rate-limit backoff, and explicit server Retry-After
so engine switches and manual resets clear only local engine backoff without bypassing
valid origin-level access restrictions.
"""

import asyncio
import time
from contextlib import asynccontextmanager

import httpx
from sqlalchemy.orm import Session

from seekbell.collectors.http import timeout_code
from seekbell.db.models import WebsiteRequestState
from seekbell.db.transactions import database_call, write_session
from seekbell.domain.errors import SourceDeferred, SourceFailure

REQUEST_GAP = 2
MANUAL_RETRY_GAP = 60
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


def request_state_detail(session: Session, website_id: str, now: float, *, manual: bool = False):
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
    row = session.get(WebsiteRequestState, website_id) if website_id == "linuxdo" else None
    if row is None:
        return empty

    site_limit_until = max(row.retry_after_until, row.rate_limit_until, row.site_cooldown_until)
    if site_limit_until <= now:
        site_limit_until = 0.0
        site_limit_reason = None
        site_limit_code = None
    elif row.retry_after_until == site_limit_until and row.retry_after_until > now:
        site_limit_reason = "server_retry_after"
        site_limit_code = (
            "http_429"
            if row.rate_limit_until == site_limit_until
            else row.site_cooldown_code
            if row.site_cooldown_until == site_limit_until and row.site_cooldown_code
            else "server_retry_after"
        )
    elif row.rate_limit_until == site_limit_until and row.rate_limit_until > now:
        site_limit_reason = "rate_limit"
        site_limit_code = "http_429"
    else:
        site_limit_reason = "site_cooldown"
        site_limit_code = row.site_cooldown_code or "access_challenge"

    if manual:
        until = max(row.next_request_at, row.next_manual_at, row.retry_after_until)
        if row.retry_after_until > now and row.retry_after_until == until:
            code, reason = "server_retry_after", "server_retry_after"
        elif row.next_manual_at > now:
            code, reason = "manual_cooldown", "manual_cooldown"
        else:
            code = "source_cooldown"
            reason = "request_gap" if row.next_request_at > now else None
    else:
        until = max(
            row.next_request_at,
            row.retry_after_until,
            row.rate_limit_until,
            row.site_cooldown_until,
            row.engine_backoff_until,
            row.blocked_until,
        )
        if until <= now:
            code, reason = None, None
        elif row.retry_after_until == until and row.retry_after_until > now:
            reason = "server_retry_after"
            code = row.error_code or "server_retry_after"
        elif row.rate_limit_until == until and row.rate_limit_until > now:
            reason = "rate_limit"
            code = "http_429"
        elif row.site_cooldown_until == until and row.site_cooldown_until > now:
            reason = "site_cooldown"
            code = row.site_cooldown_code or row.error_code or "access_challenge"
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
        "rate_limit_until": row.rate_limit_until if row.rate_limit_until > now else 0.0,
        "site_cooldown_until": row.site_cooldown_until if row.site_cooldown_until > now else 0.0,
        "engine_backoff_until": row.engine_backoff_until if row.engine_backoff_until > now else 0.0,
        "next_manual_at": row.next_manual_at if row.next_manual_at > now else 0.0,
        "next_request_at": row.next_request_at if row.next_request_at > now else 0.0,
    }


def request_state(session, website_id, now, *, manual=False):
    detail = request_state_detail(session, website_id, now, manual=manual)
    return detail["until"], detail["code"]


def clear_engine_backoff(session: Session, website_id: str, *, now: float) -> dict:
    """Clear only engine-local failure backoff; preserve Retry-After, 429, and site cooldown."""
    row = session.get(WebsiteRequestState, website_id) if website_id == "linuxdo" else None
    if row is not None:
        row.engine_backoff_until = 0
        row.engine_backoff_engine_id = None
        row.engine_backoff_code = None
        row.engine_backoff_failures = 0
        _sync_summary(row, now)
    return request_state_detail(session, website_id, now)


class WebsiteRequestBudget:
    def __init__(self, engine, *, clock=time.time):
        self.engine, self.clock = engine, clock
        self.lock = asyncio.Lock()

    def reserve(self, now, *, manual=False):
        with write_session(self.engine) as session:
            row = session.get(WebsiteRequestState, "linuxdo")
            until, code = request_state(session, "linuxdo", now, manual=manual)
            if until <= now:
                row.next_request_at = now + REQUEST_GAP
                if manual:
                    row.next_manual_at = now + MANUAL_RETRY_GAP
            return until, code

    def failed(self, error, now, *, engine_id=None, origin_only=False):
        with write_session(self.engine) as session:
            row = session.get(WebsiteRequestState, "linuxdo")
            actual_engine = engine_id or getattr(error, "engine", None)
            if error.retry_after:
                row.retry_after_until = max(
                    row.retry_after_until, now + min(MAX_RETRY_AFTER, error.retry_after)
                )
            if error.code in RATE_LIMIT_FAILURES:
                row.rate_limit_failures = min(6, row.rate_limit_failures + 1)
                row.rate_limit_until = max(
                    row.rate_limit_until,
                    now + retry_delay(error.code, row.rate_limit_failures),
                    row.retry_after_until,
                )
                row.error_code = error.code
            elif origin_only:
                # Obsolete-generation requests still honor explicit Retry-After / 429,
                # but never pollute the new cycle with old engine or old access backoff.
                _sync_summary(row, now)
                return
            elif error.code in SITE_ACCESS_FAILURES:
                row.site_cooldown_failures = min(6, row.site_cooldown_failures + 1)
                row.site_cooldown_until = max(
                    row.site_cooldown_until,
                    now + retry_delay(error.code, row.site_cooldown_failures),
                    row.retry_after_until,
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

    def succeeded(self):
        with write_session(self.engine) as session:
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
            if timeout is None:
                yield
            else:
                async with asyncio.timeout(timeout):
                    yield
            return
        if self.lock.locked():
            raise SourceDeferred(self.clock() + REQUEST_GAP, "source_busy")
        async with self.lock:
            until, code = await database_call(self.reserve, self.clock(), manual=manual)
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
                still_current = (
                    True if is_current is None else bool(await database_call(is_current))
                )
                if error.code in SITE_FAILURES and (
                    not auxiliary or error.code in ORIGIN_FAILURES or error.retry_after
                ):
                    await database_call(
                        self.failed,
                        error,
                        self.clock(),
                        engine_id=engine_id or error.engine,
                        origin_only=not still_current,
                    )
                raise
            else:
                still_current = (
                    True if is_current is None else bool(await database_call(is_current))
                )
                if not auxiliary and still_current:
                    await database_call(self.succeeded)

    def view(self, website_id):
        with Session(self.engine) as session:
            return request_state(session, website_id, self.clock())

    def view_detail(self, website_id, *, manual=False):
        with Session(self.engine) as session:
            return request_state_detail(session, website_id, self.clock(), manual=manual)
