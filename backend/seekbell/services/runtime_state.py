"""Runtime state cycle management for RSS sources and community hotlists.

Separates website configuration, active runtime cycle state, historical data, and
origin-level request budgets. Starting a new cycle increments the persisted
`state_generation` inside a transaction so in-flight work from an older cycle
cannot overwrite the new cycle or resurrect archived faults.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from seekbell.db.models import (
    HotlistProbe,
    HotlistRuntimeState,
    Source,
    SourceProbe,
    SourceState,
    WebsiteInstallation,
)
from seekbell.services.alerts import CLOSE_REASONS, close_fault
from seekbell.services.collectors import resolve_hotlist_engine, website_engine_settings
from seekbell.services.request_budget import clear_local_backoff


def get_hotlist_runtime_state(session: Session, website_id: str) -> HotlistRuntimeState:
    row = session.get(HotlistRuntimeState, website_id)
    if row is None:
        row = HotlistRuntimeState(website_id=website_id, state_generation=1)
        session.add(row)
        session.flush()
    return row


def reset_source_cycle(
    session: Session,
    website_id: str,
    *,
    reason: str,
    at: float,
    mark_baseline: bool = False,
) -> dict:
    """Start a fresh RSS runtime cycle inside the caller's write transaction.

    Clears local faults and local scheduling backoff while preserving historical posts,
    runs, rule hits, deliveries, ledgers, existing baseline (unless `mark_baseline=True`),
    and explicit server Retry-After.
    """
    if reason not in CLOSE_REASONS:
        raise ValueError(f"Unsupported reset reason: {reason}")
    source = session.scalar(select(Source).where(Source.website_id == website_id))
    if source is None:
        raise ValueError("Unknown website source")
    state = session.get(SourceState, source.id)
    if state is None:
        raise ValueError("Unknown source state")

    state.state_generation = int(state.state_generation or 1) + 1
    state.failures = 0
    state.last_error_code = None
    state.next_attempt_at = min(state.next_attempt_at, at)
    state.state_reset_at = at
    state.state_reset_reason = reason
    if mark_baseline:
        state.needs_baseline = True

    archived_event_id = close_fault(session, "source:" + source.id, reason_code=reason, at=at)

    # Clear local failure backoff from any previous-cycle probe while keeping the probe row
    # intact as old-generation historical evidence (marked stale by state_generation).
    probe = session.get(SourceProbe, source.id)
    if probe is not None and probe.status in ("failure", "deferred"):
        probe.next_attempt_at = min(probe.next_attempt_at, at)

    wait = clear_local_backoff(
        session, website_id, now=at, clear_engine_backoff=True, clear_pacing=True
    )
    session.flush()
    return {
        "website_id": website_id,
        "source_id": source.id,
        "state_generation": state.state_generation,
        "reset_at": at,
        "reason": reason,
        "fault_archived": archived_event_id is not None,
        "wait": wait,
    }


def reset_hotlist_cycle(
    session: Session,
    website_id: str,
    *,
    reason: str,
    at: float,
) -> dict:
    """Start a fresh hotlist runtime cycle inside the caller's write transaction.

    Clears hotlist local faults and local scheduling backoff while preserving formal
    HotlistSnapshot cache rows, RSS's independent engine backoff, and explicit server Retry-After.
    """
    if reason not in CLOSE_REASONS:
        raise ValueError(f"Unsupported reset reason: {reason}")
    row = get_hotlist_runtime_state(session, website_id)
    row.state_generation = int(row.state_generation or 1) + 1
    row.state_reset_at = at
    row.state_reset_reason = reason

    for probe in session.scalars(select(HotlistProbe).where(HotlistProbe.website_id == website_id)):
        if probe.status in ("failure", "deferred"):
            probe.next_attempt_at = min(probe.next_attempt_at, at)

    # Clear local shared site/429 backoff so hotlist recovery/engine switches are not stuck
    # behind local cooldowns, while preserving RSS's engine_backoff_* and explicit Retry-After.
    wait = clear_local_backoff(
        session, website_id, now=at, clear_engine_backoff=False, clear_pacing=False
    )
    session.flush()
    return {
        "website_id": website_id,
        "state_generation": row.state_generation,
        "reset_at": at,
        "reason": reason,
        "wait": wait,
    }


def source_cycle_matches(
    session: Session,
    source_id: str,
    *,
    expected_generation: int,
    expected_engine_id: str | None = None,
    require_installed: bool = True,
) -> bool:
    """In-transaction check whether an RSS source cycle is still current."""
    source = session.get(Source, source_id)
    state = session.get(SourceState, source_id)
    if source is None or state is None:
        return False
    if require_installed and session.get(WebsiteInstallation, source.website_id) is None:
        return False
    if int(state.state_generation or 1) != expected_generation:
        return False
    if expected_engine_id is not None:
        rss_id, _ = website_engine_settings(session, source.website_id)
        if rss_id != expected_engine_id:
            return False
    return True


def hotlist_cycle_matches(
    session: Session,
    website_id: str,
    *,
    expected_generation: int,
    expected_engine_id: str | None = None,
    require_installed: bool = True,
) -> bool:
    """In-transaction check whether a hotlist runtime cycle is still current."""
    if require_installed and session.get(WebsiteInstallation, website_id) is None:
        return False
    row = session.get(HotlistRuntimeState, website_id)
    current_gen = int(row.state_generation or 1) if row is not None else 1
    if current_gen != expected_generation:
        return False
    if expected_engine_id is not None:
        _, effective_id = resolve_hotlist_engine(session, website_id)
        if effective_id != expected_engine_id:
            return False
    return True


def is_source_cycle_current(
    engine,
    source_id: str,
    *,
    expected_generation: int,
    expected_engine_id: str | None = None,
    require_installed: bool = True,
) -> bool:
    with Session(engine) as session:
        return source_cycle_matches(
            session,
            source_id,
            expected_generation=expected_generation,
            expected_engine_id=expected_engine_id,
            require_installed=require_installed,
        )


def is_hotlist_cycle_current(
    engine,
    website_id: str,
    *,
    expected_generation: int,
    expected_engine_id: str | None = None,
    require_installed: bool = True,
) -> bool:
    with Session(engine) as session:
        return hotlist_cycle_matches(
            session,
            website_id,
            expected_generation=expected_generation,
            expected_engine_id=expected_engine_id,
            require_installed=require_installed,
        )
