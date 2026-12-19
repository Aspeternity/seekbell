import asyncio
import copy
import math
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from sqlalchemy import Engine, and_, or_, select

from seekbell.db.models import (
    Administrator,
    DeliveredPost,
    DeliveryAttempt,
    NotificationTarget,
    Outbox,
    OutboxContribution,
    RuleHit,
    SystemState,
    Task,
    TaskVersion,
)
from seekbell.db.transactions import database_call, write_session
from seekbell.domain.delivery import DeliveryPolicy, SendResult
from seekbell.notifiers.base import Notifier
from seekbell.services.alerts import observe, recover_delivery_target
from seekbell.services.configuration import identifier, target_snapshot
from seekbell.services.display import notification_context
from seekbell.services.fault_guide import AUTO, delivery_guide
from seekbell.services.history import read_session

IDLE_PROBE_DELAYS: tuple[float, ...] = (60, 120, 300, 600, 900)
# Only read-only probes that match the nature of the fault may auto-recover it.
PROBEABLE_KINDS = frozenset({"telegram", "bark", "smtp"})
NON_PROBEABLE_CODES = frozenset(
    {
        "http_result_unknown",
        "invalid_response",
        "unexpected_response_encoding",
        "response_too_large",
        "invalid_notifier_result",
        "send_timeout",
        "send_exception",
        "notifier_exception",
        "lease_expired",
        "smtp_result_unknown",
        "http_timeout",
        "telegram_timeout",
        "bark_timeout",
        "webhook_timeout",
    }
)


@dataclass(frozen=True)
class Claim:
    event_id: str
    token: str
    sequence: int
    payload: dict
    target_snapshot: dict


class DeliveryWorker:
    def __init__(
        self,
        engine: Engine,
        notifiers: dict[str, Notifier],
        *,
        policy: DeliveryPolicy | None = None,
        clock: Callable[[], float] = time.time,
        managed: bool = False,
        tick: float = 1,
    ):
        self.engine = engine
        self.notifiers = notifiers
        self.policy = policy or DeliveryPolicy()
        self.clock = clock
        self.managed, self.tick = managed, tick
        self.last_loop_at: float | None = None
        # In-memory schedule per target_id: (generation, revision, failures, next_probe_at).
        self._probe_schedule: dict[str, tuple[int, int, int, float]] = {}

    @staticmethod
    def _active_tasks(session, event_id: str) -> list[dict]:
        rows = session.execute(
            select(RuleHit, TaskVersion)
            .join(OutboxContribution, OutboxContribution.hit_id == RuleHit.id)
            .join(Task, Task.id == RuleHit.task_id)
            .join(
                TaskVersion,
                (TaskVersion.task_id == RuleHit.task_id)
                & (TaskVersion.version == RuleHit.task_version),
            )
            .where(
                OutboxContribution.event_id == event_id,
                OutboxContribution.active.is_(True),
                Task.enabled.is_(True),
                Task.deleted_at.is_(None),
            )
            .order_by(RuleHit.task_id, RuleHit.task_version)
        ).all()
        return [
            {"id": hit.task_id, "version": hit.task_version, "name": version.name}
            for hit, version in rows
        ]

    @staticmethod
    def _release(event: Outbox) -> None:
        event.lease_token = None
        event.lease_until = None

    def claim(self, *, at: float) -> Claim | None:
        with write_session(self.engine) as session:
            if self.managed and session.get(Administrator, 1) is None:
                return None
            events = session.scalars(
                select(Outbox)
                .where(
                    or_(
                        and_(Outbox.status.in_(("pending", "retry")), Outbox.available_at <= at),
                        and_(Outbox.status == "leased", Outbox.lease_until <= at),
                    )
                )
                .order_by(Outbox.available_at, Outbox.created_at, Outbox.id)
            ).all()
            for event in events:
                if event.status == "leased":
                    previous = session.scalar(
                        select(DeliveryAttempt).where(
                            DeliveryAttempt.lease_token == event.lease_token
                        )
                    )
                    if previous is not None and previous.result == "in_progress":
                        previous.result = "unknown"
                        previous.error_code = "lease_expired"
                        previous.finished_at = at
                    event.uncertain = True
                    event.last_result = "unknown"
                    event.last_error_code = "lease_expired"

                receipt_key = (event.website_id, event.external_post_id, event.target_id)
                if session.get(DeliveredPost, receipt_key) is not None:
                    event.status = "sent"
                    event.last_result = "success"
                    event.last_error_code = None
                    event.completed_at = at
                    self._release(event)
                    continue
                target = session.get(NotificationTarget, event.target_id)
                tasks = self._active_tasks(session, event.id)
                if (
                    event.cancel_requested
                    or target.deleted_at is not None
                    or not target.enabled
                    or not tasks
                ):
                    event.status = "cancelled"
                    event.last_error_code = "delivery_cancelled"
                    event.completed_at = at
                    self._release(event)
                    continue
                if event.attempt_count >= self.policy.max_attempts:
                    event.status = "failed"
                    event.last_error_code = "attempts_exhausted"
                    event.completed_at = at
                    self._release(event)
                    continue

                token = identifier()
                event.payload = {**copy.deepcopy(event.payload), "matched_tasks": tasks}
                event.status = "leased"
                event.lease_token = token
                event.lease_until = at + self.policy.lease_seconds
                event.attempt_count += 1
                session.add(
                    DeliveryAttempt(
                        event_id=event.id,
                        sequence=event.attempt_count,
                        lease_token=token,
                        started_at=at,
                        result="in_progress",
                    )
                )
                return Claim(
                    event.id,
                    token,
                    event.attempt_count,
                    notification_context(session, event.payload),
                    copy.deepcopy(event.target_snapshot),
                )
        return None

    def finish(self, claim: Claim, result: SendResult, *, at: float) -> bool:
        with write_session(self.engine) as session:
            event = session.get(Outbox, claim.event_id)
            attempt = session.scalar(
                select(DeliveryAttempt).where(DeliveryAttempt.lease_token == claim.token)
            )
            if event is None or attempt is None:
                return False
            target = session.get(NotificationTarget, event.target_id)
            if (
                event.status == "leased"
                and event.lease_token == claim.token
                and target.deleted_at is None
                and target.enabled
                and target.revision == claim.target_snapshot.get("revision")
            ):
                observe(
                    session,
                    "delivery:" + target.id,
                    result.status != "success",
                    label="自动通知：" + target.name,
                    code=result.code,
                    at=at,
                )
            key = (event.website_id, event.external_post_id, event.target_id)
            if result.status == "success" and session.get(DeliveredPost, key) is None:
                session.add(
                    DeliveredPost(
                        website_id=event.website_id,
                        external_post_id=event.external_post_id,
                        target_id=event.target_id,
                        event_id=event.id,
                        delivered_at=at,
                    )
                )
            if event.status != "leased" or event.lease_token != claim.token:
                # An old worker cannot overwrite a newer lease. Preserve late evidence.
                attempt.late_result = result.status
                attempt.late_finished_at = at
                if result.status == "success" and event.status != "leased":
                    # No newer worker owns the event; reflect the proven late receipt.
                    event.status = "sent"
                    event.last_result = "success"
                    event.last_error_code = None
                if event.status in ("sent", "failed", "cancelled"):
                    event.completed_at = at
                return False

            attempt.result = result.status
            attempt.error_code = result.code
            attempt.finished_at = at
            event.last_result = result.status
            event.last_error_code = result.code
            if result.status == "unknown":
                event.uncertain = True
            target = session.get(NotificationTarget, event.target_id)
            known_success = (
                result.status == "success" or session.get(DeliveredPost, key) is not None
            )
            if known_success:
                event.status = "sent"
                event.last_result = "success"
                event.last_error_code = None
            elif (
                event.cancel_requested
                or target.deleted_at is not None
                or not target.enabled
                or not self._active_tasks(session, event.id)
            ):
                event.status = "cancelled"
                event.last_error_code = result.code or "delivery_cancelled"
            elif (
                result.status == "permanent_error"
                or event.attempt_count >= self.policy.max_attempts
            ):
                event.status = "failed"
                event.last_error_code = result.code or "attempts_exhausted"
            else:
                event.status = "retry"
                event.available_at = at + self.policy.retry_delay(
                    event.attempt_count, result.retry_after
                )
            if event.status in ("sent", "failed", "cancelled"):
                event.completed_at = at
            self._release(event)
            return True

    async def run_once(self) -> str | None:
        claim = await database_call(self.claim, at=self.clock())
        if claim is None:
            return None
        notifier = self.notifiers.get(claim.target_snapshot["kind"])
        if notifier is None:
            result = SendResult(status="permanent_error", code="unsupported_notifier")
        else:
            try:
                result = await asyncio.wait_for(
                    notifier.send(claim.target_snapshot, claim.payload),
                    timeout=self.policy.send_timeout_seconds,
                )
                if not isinstance(result, SendResult):
                    result = SendResult(status="unknown", code="invalid_notifier_result")
            except TimeoutError:
                result = SendResult(status="unknown", code="send_timeout")
            except Exception:
                result = SendResult(status="unknown", code="send_exception")
        await database_call(self.finish, claim, result, at=self.clock())
        return claim.event_id

    def clear_probe_state(self, target_id: str | None = None) -> None:
        if target_id is None:
            self._probe_schedule.clear()
        else:
            self._probe_schedule.pop(target_id, None)

    @staticmethod
    def _probe_delay(failures: int, retry_after: float | None = None) -> float:
        index = min(max(0, failures), len(IDLE_PROBE_DELAYS) - 1)
        return max(IDLE_PROBE_DELAYS[index], retry_after or 0)

    def _supports_probe(self, kind: str) -> bool:
        if kind not in PROBEABLE_KINDS:
            return False
        notifier = self.notifiers.get(kind)
        return notifier is not None and callable(getattr(notifier, "probe", None))

    def _claim_idle_probe(self, *, at: float) -> tuple[str, int, dict, float] | None:
        """Select one faulty, active, queue-empty target due for a read-only recovery probe."""
        with read_session(self.engine) as session:
            if self.managed and session.get(Administrator, 1) is None:
                return None
            faulty_states = session.scalars(
                select(SystemState).where(
                    SystemState.fault.is_(True),
                    SystemState.component.startswith("delivery:", autoescape=True),
                )
            ).all()
            active_ids: set[str] = set()
            for state in faulty_states:
                target_id = state.component.partition(":")[2]
                active_ids.add(target_id)
                target = session.get(NotificationTarget, target_id)
                if (
                    target is None
                    or target.deleted_at is not None
                    or not target.enabled
                    or not target.config_ciphertext
                    or not self._supports_probe(target.kind)
                ):
                    self._probe_schedule.pop(target_id, None)
                    continue
                if state.code in NON_PROBEABLE_CODES or delivery_guide(state.code).handling != AUTO:
                    self._probe_schedule.pop(target_id, None)
                    continue
                # Skip probing while automatic deliveries/retries are still active for this target.
                open_event = session.scalar(
                    select(Outbox.id)
                    .where(
                        Outbox.target_id == target_id,
                        Outbox.status.in_(("pending", "retry", "leased")),
                    )
                    .limit(1)
                )
                if open_event is not None:
                    self._probe_schedule.pop(target_id, None)
                    continue
                entry = self._probe_schedule.get(target_id)
                if entry is None or entry[0] != state.generation or entry[1] != target.revision:
                    # Wait one initial interval after the latest attempt (or fault start) before
                    # sending the first read-only probe.
                    last_attempt_at = session.scalar(
                        select(DeliveryAttempt.finished_at)
                        .join(Outbox, Outbox.id == DeliveryAttempt.event_id)
                        .where(
                            Outbox.target_id == target_id,
                            DeliveryAttempt.finished_at.is_not(None),
                        )
                        .order_by(DeliveryAttempt.id.desc())
                        .limit(1)
                    )
                    anchor = max(state.updated_at, last_attempt_at or 0.0)
                    first_due = anchor + self._probe_delay(0)
                    entry = (state.generation, target.revision, 0, first_due)
                    self._probe_schedule[target_id] = entry
                generation, revision, failures, next_due = entry
                if at < next_due:
                    continue
                # Reserve the next slot immediately so a single failure advances backoff cleanly.
                self._probe_schedule[target_id] = (
                    generation,
                    revision,
                    failures + 1,
                    at + self._probe_delay(failures + 1),
                )
                return target_id, generation, target_snapshot(target), at
            for stale_id in list(self._probe_schedule):
                if stale_id not in active_ids:
                    self._probe_schedule.pop(stale_id, None)
            return None

    def _finish_idle_probe(
        self,
        target_id: str,
        generation: int,
        snapshot: dict,
        started_at: float,
        result: SendResult | None,
        *,
        at: float,
    ) -> bool:
        if result is None:
            self._probe_schedule.pop(target_id, None)
            return False
        if result.status == "success":
            with write_session(self.engine) as session:
                state = session.get(SystemState, "delivery:" + target_id)
                if state is None or not state.fault or state.generation != generation:
                    self._probe_schedule.pop(target_id, None)
                    return False
                recovered = recover_delivery_target(
                    session,
                    target_id,
                    snapshot_revision=snapshot.get("revision"),
                    started_at=started_at,
                    at=at,
                    code=result.code,
                )
            self._probe_schedule.pop(target_id, None)
            return recovered is not None
        if result.status == "permanent_error":
            # Stop probing this (generation, revision) without mutating the original delivery
            # fault code (e.g. a custom proxy may not expose /ping or /getMe).
            revision = snapshot.get("revision")
            if isinstance(revision, int):
                self._probe_schedule[target_id] = (
                    generation,
                    revision,
                    len(IDLE_PROBE_DELAYS),
                    math.inf,
                )
            else:
                self._probe_schedule.pop(target_id, None)
            return False
        if result.retry_after:
            entry = self._probe_schedule.get(target_id)
            if entry is not None and entry[0] == generation:
                gen, rev, failures, next_due = entry
                self._probe_schedule[target_id] = (
                    gen,
                    rev,
                    failures,
                    max(next_due, at + result.retry_after),
                )
        return False

    async def probe_idle_once(self) -> str | None:
        claimed = await database_call(self._claim_idle_probe, at=self.clock())
        if claimed is None:
            return None
        target_id, generation, snapshot, started_at = claimed
        notifier = self.notifiers.get(snapshot["kind"])
        probe_fn = getattr(notifier, "probe", None) if notifier is not None else None
        if probe_fn is None:
            self._probe_schedule.pop(target_id, None)
            return None
        try:
            result = await asyncio.wait_for(
                probe_fn(snapshot), timeout=self.policy.send_timeout_seconds
            )
            if result is not None and not isinstance(result, SendResult):
                result = SendResult(status="unknown", code="invalid_notifier_result")
        except TimeoutError:
            result = SendResult(status="unknown", code="send_timeout")
        except Exception:
            result = SendResult(status="unknown", code="send_exception")
        await database_call(
            self._finish_idle_probe,
            target_id,
            generation,
            snapshot,
            started_at,
            result,
            at=self.clock(),
        )
        return target_id

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            event_id = await self.run_once()
            probed_id = None
            if event_id is None:
                probed_id = await self.probe_idle_once()
            self.last_loop_at = self.clock()
            if event_id is None and probed_id is None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self.tick)
