"""Bounded asynchronous device I/O; policy decides what to do with the evidence."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum, auto
from math import isfinite
from typing import TYPE_CHECKING, Generic, TypeVar
from uuid import uuid4

if TYPE_CHECKING:
    from .action_journal import ActionJournal

T = TypeVar("T")


class Outcome(Enum):
    CONFIRMED = auto()
    NOT_SENT = auto()
    REJECTED = auto()
    SENT_UNCONFIRMED = auto()


class Issue(Enum):
    OFFLINE = auto()
    STALE_FEEDBACK = auto()
    INVALID_FEEDBACK = auto()
    UNVERIFIED_FEEDBACK = auto()
    STATE_MISMATCH = auto()
    READ_FAILED = auto()
    DEADLINE_EXPIRED = auto()
    ACK_TIMEOUT = auto()
    TRANSPORT_UNCERTAIN = auto()
    SERVICE_UNAVAILABLE = auto()
    COMMAND_REJECTED = auto()


class Source(Enum):
    DEVICE = auto()
    ENTITY_REPORT = auto()


@dataclass(frozen=True)
class Observation(Generic[T]):
    value: T
    observed_at: datetime | None
    source: Source
    changed_at: datetime | None = None


@dataclass(frozen=True)
class Result(Generic[T]):
    outcome: Outcome
    issues: tuple[Issue, ...] = ()
    observation: Observation[T] | None = None
    attempts: int = 0
    action_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome is Outcome.CONFIRMED


class Submission(Enum):
    """Transport receipt only: ACCEPTED never means the device obeyed."""
    ACCEPTED = auto()
    NOT_DISPATCHED = auto()
    REJECTED = auto()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(instant: datetime) -> bool:
    return isinstance(instant, datetime) and instant.utcoffset() is not None


class ReadableDevice(Generic[T]):
    """Validate evidence without updating its age when read from a cache."""

    def __init__(self, reader: Callable[[], Awaitable[Observation[T] | None]], *,
                 max_age: float, now: Callable[[], datetime] = utcnow):
        if not isfinite(max_age) or max_age <= 0:
            raise ValueError("Observation max_age must be positive and finite")
        self._reader = reader
        self._max_age = max_age
        self._now = now

    def valid_value(self, value: T) -> bool:
        return True

    async def observe(self, *, timeout: float, after: datetime | None = None,
                      device_only: bool = False) -> Result[T]:
        """Return valid evidence; stale values may be displayed but not used as proof."""
        if not isfinite(timeout) or timeout <= 0:
            return Result(Outcome.NOT_SENT, (Issue.DEADLINE_EXPIRED,))
        if after is not None and not _aware(after):
            raise ValueError("Observation boundary must be timezone-aware")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            async with asyncio.timeout_at(deadline):
                value = await self._reader()
        except TimeoutError:
            return Result(Outcome.NOT_SENT, (Issue.DEADLINE_EXPIRED,))
        except Exception:
            return Result(Outcome.NOT_SENT, (Issue.READ_FAILED,))
        if loop.time() >= deadline:
            return Result(Outcome.NOT_SENT, (Issue.DEADLINE_EXPIRED,))
        if value is None:
            return Result(Outcome.NOT_SENT, (Issue.OFFLINE,))
        if (not isinstance(value, Observation) or not _aware(value.observed_at)
                or not isinstance(value.source, Source) or not self.valid_value(value.value)):
            return Result(Outcome.NOT_SENT, (Issue.INVALID_FEEDBACK,))
        age = (self._now() - value.observed_at).total_seconds()
        if not 0 <= age <= self._max_age or (after is not None and value.observed_at <= after):
            return Result(Outcome.NOT_SENT, (Issue.STALE_FEEDBACK,), value)
        if device_only and value.source is not Source.DEVICE:
            return Result(Outcome.NOT_SENT, (Issue.UNVERIFIED_FEEDBACK,), value)
        return Result(Outcome.CONFIRMED, observation=value)


class PowerMeter(ReadableDevice[float]):
    """Power in watts; a genuine 0 W reading is not missing data."""

    def valid_value(self, value: float) -> bool:
        try:
            return type(value) in (int, float) and isfinite(value)
        except OverflowError:
            return False


class OffDevice(ReadableDevice[str]):
    """Explicit, bounded Off operation for one bound entity; never sends On."""

    def __init__(self, reader: Callable[[], Awaitable[Observation[str] | None]],
                 submit_off: Callable[[], Awaitable[Submission]], *,
                 max_age: float, retry_interval: float = 0.25,
                 now: Callable[[], datetime] = utcnow):
        super().__init__(reader, max_age=max_age, now=now)
        if not isfinite(retry_interval) or retry_interval <= 0:
            raise ValueError("Retry interval must be positive and finite")
        self._submit_off = submit_off
        self._retry_interval = retry_interval
        self._command_lock = asyncio.Lock()

    async def request_off(self, *, timeout: float, max_attempts: int = 1,
                          journal: ActionJournal | None = None) -> Result[str]:
        """Retry only idempotent Off, and only after independent proof it is still on.

        Cancellation by the caller propagates. It must never be interpreted as proof
        an in-flight command was not sent.
        """
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        if not isfinite(timeout) or timeout <= 0:
            return Result(Outcome.NOT_SENT, (Issue.DEADLINE_EXPIRED,))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        attempts = 0
        maybe_sent = False
        dispatching = False
        issues: dict[Issue, None] = {}
        latest = None
        action_id = uuid4().hex if journal is not None else None
        attempt_issues: dict[Issue, None] = {}
        attempt_feedback = None
        pending = False

        def finish(outcome, *additional):
            nonlocal pending
            if pending and journal is not None:
                pending = False
                attempt_issues.update(dict.fromkeys(additional))
                journal.response(action_id, attempts, self._now(), outcome, attempt_issues, attempt_feedback)

        def result(outcome, *additional):
            finish(outcome, *additional)
            return Result(outcome, tuple(dict.fromkeys((*issues, *additional))), latest, attempts,
                          action_id if attempts else None)

        try:
            async with asyncio.timeout_at(deadline):
                async with self._command_lock:
                    while loop.time() < deadline:
                        boundary = self._now()
                        attempts += 1
                        if journal is not None:
                            attempt_issues.clear()
                            attempt_feedback = None
                            journal.action(action_id, attempts, boundary, type(self).__name__)
                            pending = True
                        previous_maybe_sent, maybe_sent = maybe_sent, True
                        try:
                            dispatching = True
                            submission = await self._submit_off()
                            dispatching = False
                        except TimeoutError:
                            return result(Outcome.SENT_UNCONFIRMED,
                                          Issue.DEADLINE_EXPIRED, Issue.TRANSPORT_UNCERTAIN)
                        except Exception:
                            return result(Outcome.SENT_UNCONFIRMED, Issue.TRANSPORT_UNCERTAIN)
                        if (submission is Submission.NOT_DISPATCHED
                                or submission is Submission.REJECTED):
                            maybe_sent = previous_maybe_sent
                            if submission is Submission.NOT_DISPATCHED:
                                outcome, issue = Outcome.NOT_SENT, Issue.SERVICE_UNAVAILABLE
                            else:
                                outcome, issue = Outcome.REJECTED, Issue.COMMAND_REJECTED
                            # This attempt can be rejected while an earlier one is unresolved.
                            finish(outcome, issue)
                            return result(Outcome.SENT_UNCONFIRMED if maybe_sent else outcome, issue)
                        if submission is not Submission.ACCEPTED:
                            return result(Outcome.SENT_UNCONFIRMED, Issue.TRANSPORT_UNCERTAIN)
                        while loop.time() < deadline:
                            evidence = await self.observe(timeout=deadline-loop.time(),
                                                          after=boundary, device_only=True)
                            # A read can expire before cancellation is delivered.
                            # Keep the last in-time sample for diagnostics only.
                            if loop.time() >= deadline:
                                break
                            latest = evidence.observation
                            issues.update(dict.fromkeys(evidence.issues))
                            if pending:
                                attempt_feedback = latest
                                attempt_issues.update(dict.fromkeys(evidence.issues))
                            if evidence.ok:
                                if latest is not None and latest.value == "off":
                                    return result(Outcome.CONFIRMED)
                                issues[Issue.STATE_MISMATCH] = None
                                attempt_issues[Issue.STATE_MISMATCH] = None
                                if attempts < max_attempts:
                                    finish(Outcome.SENT_UNCONFIRMED)
                                    # Avoid immediate redispatch on a still-changing device.
                                    await asyncio.sleep(self._retry_interval)
                                    break
                            await asyncio.sleep(self._retry_interval)
        except asyncio.CancelledError:
            finish(Outcome.SENT_UNCONFIRMED, Issue.TRANSPORT_UNCERTAIN)
            raise
        except TimeoutError:
            pass
        if dispatching:
            return result(Outcome.SENT_UNCONFIRMED, Issue.DEADLINE_EXPIRED,
                          Issue.TRANSPORT_UNCERTAIN)
        if maybe_sent:
            return result(Outcome.SENT_UNCONFIRMED, Issue.ACK_TIMEOUT, Issue.DEADLINE_EXPIRED)
        return result(Outcome.NOT_SENT, Issue.DEADLINE_EXPIRED)


class ClimateDevice(OffDevice):
    def valid_value(self, value: str) -> bool:
        return value in ("off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only")


class CutoffSwitch(OffDevice):
    def valid_value(self, value: str) -> bool:
        return value in ("on", "off")
