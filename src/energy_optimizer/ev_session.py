"""EV-only session supervision. No device client, service calls or export route.

Events are policy outputs. The host serialises calls on one event loop, stores
state before publishing an event, and supplies a clock independent of telemetry.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from math import isclose, isfinite
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from energy_optimizer.solar_headroom import SAMPLE, VERSION, review_times
from energy_optimizer.timestamps import aware_datetime, json_safe

FEEDBACK_WAIT = timedelta(minutes=3)
FRESH = timedelta(minutes=2)
LOCAL = ZoneInfo("Australia/Brisbane")
MAX_KW = 7.0


def _number(value: object) -> bool:
    return type(value) in (float, int) and isfinite(value)


def _next_block(plan: dict, now: datetime) -> tuple[datetime, datetime] | None:
    """Take exactly one complete EV interval from a fresh, successful review."""
    try:
        created = aware_datetime(plan["created_at_utc"]).astimezone(UTC)
        start = aware_datetime(plan["next_interval_start_utc"]).astimezone(UTC)
        end = start + SAMPLE
        local = start.astimezone(LOCAL)
        cutoff = local.replace(hour=7, minute=0, second=0, microsecond=0)
        ready = aware_datetime(plan["ready_by_utc"])
        kw = plan["assumptions"]["charger_kw"]
        amount = plan["next_ev_ac_kwh"]
        soc, target = plan["ev_soc_percent"], plan["ev_target_percent"]
        if (
            plan["policy_version"] == VERSION
            and plan["action"] == "CHARGE_EV"
            and plan["blockers"] == []
            and plan["assumptions"]["ev_only"] is True
            and plan["next_export_kwh"] == 0
            and _number(soc)
            and _number(target)
            and 0 <= soc < target <= 100
            and _number(kw)
            and 0 < kw <= MAX_KW
            and _number(amount)
            and isclose(amount, kw / 12)
            and created <= now <= start
            and start == review_times(created)["next_interval_start_utc"]
            and 4 <= created.astimezone(LOCAL).hour < 7
            and end <= min(cutoff, ready)
        ):
            return start, end
    except (TypeError, KeyError, ValueError, OverflowError):
        pass
    return None


@dataclass(frozen=True)
class Feedback:
    reported_at: datetime
    plugged: bool
    switch_on: bool
    power_w: float


@dataclass(frozen=True)
class SessionState:
    phase: str = "idle"
    session_id: str = ""
    changed_at: datetime | None = None
    expires: datetime | None = None
    until: datetime | None = None
    needs_check: bool = False


@dataclass(frozen=True)
class SessionEvent:
    at: datetime
    session_id: str
    action: str
    reason: str


class EVSession:
    """All timestamps are UTC. A start is consumed before any feedback arrives."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime],
        schedule: Callable[[datetime, Callable[[], None]], Callable[[], None]],
        save: Callable[[SessionState], None],
        emit: Callable[[SessionEvent], None],
        restored: SessionState | None = None,
        reassess: Callable[[datetime], None] | None = None,
        can_renew: Callable[[datetime], bool] | None = None,
    ) -> None:
        self.clock, self.schedule = clock, schedule
        self.save, self.emit = save, emit
        self.reassess = reassess
        self.can_renew = can_renew
        self.state = SessionState()
        self.reading: Feedback | None = None
        self._cancel: Callable[[], None] | None = None
        self._queued: Callable[[], None] | None = None
        self._revision = 0
        self._renew: datetime | None = None
        if restored is not None:
            self.state = restored
            if restored.phase not in ("idle", "manual"):
                # A manual handover may have occurred while the host was down.
                # Never infer ownership from a previous process or a switch.
                self._set(SessionState("check", restored.session_id, self._now()))
                self._notify("CHECK", "restart_requires_verification")

    def manual_override(self) -> None:
        """Relinquish immediately, including for a manual stop or cancelled start."""
        self._clear_queue()
        self._renew = None
        self._set(SessionState("manual", changed_at=self._now()))

    def cancel_unsent_start(self) -> None:
        """A final site veto happened before any switch request was sent."""
        if self.state.phase == "starting":
            self._set(SessionState())

    def detach(self) -> None:
        """Leave no timer behind to overwrite a successor's checkpoint."""
        self._clear_queue()
        if self.state.phase == "stopping":
            self._set(replace(self.state, phase="check", expires=None))
        if self._cancel is not None:
            self._cancel()

    def safety_stop(self, reason: str) -> None:
        """The live installation can withdraw an owned block at any time."""
        if self.state.phase in ("starting", "charging"):
            self._stop(reason, alert=True)

    def communication_lost(self) -> None:
        """Lost contact is ambiguous. Do not wait for the next telemetry poll."""
        self._clear_queue()
        self.reading = None
        if self.state.phase in ("starting", "charging"):
            self._stop("communication_lost", alert=True)
        elif self.state.phase == "stopping" and not self.state.needs_check:
            self._set(replace(self.state, phase="check", expires=None))
            self._notify("CHECK", "communication_lost")

    def _now(self) -> datetime:
        return aware_datetime(self.clock()).astimezone(UTC)

    def _set(self, state: SessionState) -> bool:
        previous = self.state
        try:
            self.save(state)
            if state.expires is not None:
                cancel = self.schedule(state.expires, lambda: self._expire(state))
            else:
                cancel = None
        except (OSError, RuntimeError):
            # Never start without a recorded claim and a working timer. Even
            # if persistence fails, an already owned interval must still end.
            self.state = SessionState("check", previous.session_id, self._now())
            if previous.phase in ("charging", "starting") and state.phase != "manual":
                self._notify("STOP", "checkpoint_failed")
            self._notify("CHECK", "checkpoint_failed")
            return False
        self.state = state
        if self._cancel is not None:
            self._cancel()
        self._cancel = cancel
        return True

    def _notify(self, action: str, reason: str) -> None:
        self.emit(SessionEvent(self._now(), self.state.session_id, action, reason))

    def _expire(self, expected: SessionState) -> None:
        if self.state is not expected:
            return
        now = self._now()
        if now < expected.expires:
            self._set(expected)
            return
        if expected.phase == "starting":
            self._stop("start_unconfirmed", alert=True)
        elif expected.phase == "charging":
            end, self._renew = self._renew, None
            if (
                end
                and end == expected.until + SAMPLE
                and now <= expected.until + timedelta(seconds=5)
                and self._charging(now)
                and (self.can_renew is None or self.can_renew(now))
            ):
                self._set(replace(expected, expires=end, until=end))
            else:
                reason = (
                    "daily_cutoff"
                    if expected.until.astimezone(LOCAL).hour == 7
                    else "interval_expired"
                )
                self._stop(reason)
        elif expected.phase == "stopping":
            self._set(replace(expected, phase="check", expires=None))
            self._notify("CHECK", "stop_unconfirmed")

    def _stop(self, reason: str, *, alert: bool = False) -> None:
        now = self._now()
        self._renew = None
        if not self._set(
            replace(
                self.state,
                phase="stopping",
                changed_at=now,
                expires=now + FEEDBACK_WAIT,
                until=None,
                needs_check=alert,
            )
        ):
            return
        self._notify("STOP", reason)
        if alert:
            self._notify("CHECK", reason)

    def _charging(self, now: datetime) -> bool:
        r = self.reading
        return bool(
            r
            and r.plugged is True
            and r.switch_on is True
            and _number(r.power_w)
            and 0 < r.power_w <= MAX_KW * 1000
            and timedelta(0) <= now - r.reported_at <= FRESH
        )

    def observe(self, reading: Feedback) -> None:
        now = self._now()
        reported = aware_datetime(reading.reported_at).astimezone(UTC)
        if reported > now or (self.reading and reported <= self.reading.reported_at):
            return
        self.reading = replace(reading, reported_at=reported)
        state = self.state
        if now - reported > FRESH:
            return
        if state.phase in ("idle", "manual"):
            if (
                reading.switch_on is True
                or (_number(reading.power_w) and reading.power_w > 0)
            ) and (
                state.phase == "idle"
                or state.changed_at.astimezone(LOCAL).date()
                < now.astimezone(LOCAL).date()
            ):
                self.manual_override()
            return
        if reported <= state.changed_at:
            return
        if state.phase in ("charging", "starting"):
            if reading.plugged is False:
                self._stop("unplugged")
            elif _number(reading.power_w) and reading.power_w > MAX_KW * 1000:
                self._stop("charger_over_limit", alert=True)
            elif (
                state.phase == "charging"
                and reading.switch_on is False
                and reading.power_w == 0
            ):
                self.manual_override()
            elif (
                state.phase == "starting"
                and self._charging(now)
                and now < state.expires
            ):
                armed = self._set(
                    replace(
                        state, phase="charging", changed_at=now, expires=state.until
                    )
                )
                if armed and self.reassess is not None:
                    # Never reuse a plan issued during the feedback delay.
                    self.reassess(now)
        elif state.phase == "stopping" and (
            reading.switch_on is False
            and _number(reading.power_w)
            and reading.power_w == 0
        ):
            # Do not clear a timeout/ambiguous delivery on delayed cloud data.
            if state.needs_check:
                self._set(replace(state, phase="check", expires=None))
            else:
                self._set(SessionState())

    def _clear_queue(self) -> None:
        self._revision += 1
        if self._queued is not None:
            self._queued()
            self._queued = None

    def _begin(self, revision: int, start: datetime, end: datetime) -> None:
        if self._revision != revision or self.state.phase != "idle":
            return
        self._clear_queue()
        now = self._now()
        sample = self.reading
        if not (
            start <= now <= start + timedelta(seconds=5)
            and sample
            and sample.plugged is True
            and sample.switch_on is False
            and _number(sample.power_w)
            and sample.power_w == 0
            and timedelta(0) <= now - sample.reported_at <= FRESH
        ):
            return
        if self._set(
            SessionState(
                "starting", uuid4().hex, now, min(end, now + FEEDBACK_WAIT), end
            )
        ):
            self._notify("START", "next_interval")

    def review(self, plan: dict) -> None:
        now = self._now()
        if plan.get("confirmed_ev_only") and self.state.phase != "charging":
            return
        if self.state.phase == "manual" and (
            self.state.changed_at.astimezone(LOCAL).date()
            < now.astimezone(LOCAL).date()
        ):
            self._set(SessionState())
        if self.state.phase == "charging":
            # A newer review may withdraw a proposed extension. No implicit
            # renewal occurs if a forecast or feedback is missing.
            block = _next_block(plan, now)
            self._renew = (
                block[1]
                if block
                and block[0] == self.state.until
                and aware_datetime(plan["created_at_utc"]) >= self.state.changed_at
                and now < self.state.until
                and self._charging(now)
                else None
            )
            return
        if self.state.phase != "idle":
            return
        self._clear_queue()
        block = _next_block(plan, now)
        if not block:
            return
        start, end = block
        revision = self._revision
        if start == now:
            self._begin(revision, start, end)
        else:
            self._queued = self.schedule(
                start, lambda: self._begin(revision, start, end)
            )


def open_session(
    checkpoint: Path,
    *,
    emit: Callable[[SessionEvent], None],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    reassess: Callable[[datetime], None] | None = None,
    can_renew: Callable[[datetime], bool] | None = None,
) -> EVSession:
    """Bind to the host's existing event loop, independent of collector wakes.

    One owner per checkpoint. The sink must be non-blocking. No charger,
    network, database, background thread or scheduling service is opened.
    """
    loop = asyncio.get_running_loop()
    temporary = checkpoint.with_suffix(checkpoint.suffix + ".next")
    if temporary.exists():
        raise ValueError("Interrupted session checkpoint needs manual review")
    restored = None
    if checkpoint.exists():
        body = json.loads(checkpoint.read_text(encoding="utf-8"))
        if not isinstance(body, dict) or set(body) != set(asdict(SessionState())):
            raise ValueError("Incomplete EV session checkpoint")
        for field in ("changed_at", "expires", "until"):
            if body[field] is not None:
                body[field] = aware_datetime(body[field]).astimezone(UTC)
        restored = SessionState(**body)
        if (restored.phase == "idle" and restored != SessionState()) or (
            restored.phase == "manual" and not restored.changed_at
        ):
            raise ValueError("Inconsistent EV session checkpoint")

    def save(state: SessionState) -> None:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(json_safe(asdict(state)), stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(checkpoint)

    def schedule(at: datetime, callback: Callable[[], None]) -> Callable[[], None]:
        # Recheck wall time if the host clock changes while waiting.
        handle = None

        def wake() -> None:
            nonlocal handle
            delay = (at - clock()).total_seconds()
            if delay <= 0:
                callback()
            else:
                handle = loop.call_later(min(delay, 10.0), wake)

        handle = loop.call_soon(wake)

        def cancel() -> None:
            handle.cancel()

        return cancel

    return EVSession(
        clock=clock,
        schedule=schedule,
        save=save,
        emit=emit,
        restored=restored,
        reassess=reassess,
        can_renew=can_renew,
    )
