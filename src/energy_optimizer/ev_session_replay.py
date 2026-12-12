"""Deterministic replay of a single EV event stream, with independent timers."""

from collections.abc import Callable
from datetime import UTC, datetime

from energy_optimizer.ev_session import EVSession, Feedback, SessionEvent
from energy_optimizer.timestamps import aware_datetime


class _Timeline:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.due: dict[Callable[[], None], datetime] = {}

    def schedule(self, at: datetime, callback: Callable[[], None]):
        self.due[callback] = at

        def cancel():
            self.due.pop(callback, None)

        return cancel

    def advance(self, at: datetime, *, inclusive: bool) -> None:
        if at < self.now:
            raise ValueError("Session events must be chronological")
        while self.due:
            callback = min(self.due, key=self.due.get)
            due = self.due[callback]
            if due > at or (due == at and not inclusive):
                break
            self.now = self.due.pop(callback)
            callback()
        self.now = at


def replay_session(reviews: list[dict], timeline: list[dict]) -> dict:
    """Use plan indexes, never caller-supplied actions. Drain outstanding timers."""
    if not isinstance(timeline, list) or not 1 <= len(timeline) <= 2000:
        raise ValueError("Expected 1 to 2000 events for one EV session replay")
    clock = _Timeline(aware_datetime(timeline[0]["at"]).astimezone(UTC))
    emitted = []
    reassessments = []
    ids: dict[str, int] = {}

    def log(event: SessionEvent) -> None:
        emitted.append(
            dict(
                at=event.at.isoformat(),
                action=event.action,
                reason=event.reason,
                session=ids.setdefault(event.session_id, len(ids) + 1),
            )
        )

    session = EVSession(
        clock=lambda: clock.now,
        schedule=clock.schedule,
        emit=log,
        reassess=lambda at: reassessments.append(at.isoformat()),
        save=lambda state: None,
    )
    for row in timeline:
        at = aware_datetime(row["at"]).astimezone(UTC)
        # A manual event or new evidence at a boundary precedes that timer.
        clock.advance(at, inclusive=False)
        keys = set(row) - {"at"}
        if keys == {"manual_override"} and row["manual_override"] is True:
            session.manual_override()
        elif keys == {"communication_lost"} and row["communication_lost"] is True:
            session.communication_lost()
        elif keys == {"reading"}:
            session.observe(Feedback(**row["reading"]))
        elif keys == {"review"}:
            idx = row["review"]
            if type(idx) is not int or not 0 <= idx < len(reviews):
                raise ValueError("Invalid EV review index")
            session.review(reviews[idx])
        else:
            raise ValueError("Expected one station, operator or review event")
    while clock.due:
        clock.advance(min(clock.due.values()), inclusive=True)
    return dict(
        no_command_issued=True,
        events=emitted,
        reassessments_utc=reassessments,
        final_phase=session.state.phase,
    )
