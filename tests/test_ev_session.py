"""EV guard tests use a deterministic wall clock and a recording sink."""

from datetime import UTC, datetime, timedelta

import pytest

from energy_optimizer.ev_session import EVSession, Feedback
from energy_optimizer.solar_headroom import VERSION

FIVE = datetime(2026, 12, 11, 19, tzinfo=UTC)  # Brisbane, Saturday morning
MIN = timedelta(minutes=1)
SEC = timedelta(seconds=1)
SEVEN = FIVE + 120 * MIN


class Clock:
    def __init__(self, start=FIVE):
        self.time = start
        self.queue = {}

    def now(self):
        return self.time

    def schedule(self, when, callback):
        self.queue[callback] = when
        return lambda: self.queue.pop(callback, None)

    def advance(self, end):
        while self.queue and min(self.queue.values()) <= end:
            fire = min(self.queue, key=self.queue.get)
            self.time = self.queue.pop(fire)
            fire()
        self.time = end


def offer(at, **changes):
    minute = at.replace(second=0, microsecond=0, minute=at.minute // 5 * 5)
    start = minute if minute == at else minute + 5 * MIN
    return (
        dict(
            policy_version=VERSION,
            action="CHARGE_EV",
            created_at_utc=at.isoformat(),
            next_interval_start_utc=start.isoformat(),
            next_ev_ac_kwh=0.55,
            next_export_kwh=0,
            blockers=[],
            ready_by_utc=SEVEN.isoformat(),
            assumptions=dict(charger_kw=6.6, ev_only=True),
            ev_target_percent=100,
            ev_soc_percent=38,
        )
        | changes
    )


@pytest.fixture
def site():
    clock = Clock()
    events, states = [], []
    guard = EVSession(
        clock=clock.now, schedule=clock.schedule, emit=events.append, save=states.append
    )
    return guard, clock, events, states


def idle(now):
    return Feedback(reported_at=now, plugged=True, switch_on=False, power_w=0)


@pytest.mark.parametrize(("minute", "allowed"), [(-1, False), (0, True), (50, True)])
def test_first_ev_review_must_be_at_or_after_four_even_when_block_starts_at_four(
    minute, allowed
):
    now = FIVE - 60 * MIN + minute * MIN
    clock = Clock(now)
    events = []
    guard = EVSession(
        clock=clock.now,
        schedule=clock.schedule,
        emit=events.append,
        save=lambda _: None,
    )
    guard.observe(idle(now))
    guard.review(offer(now))
    clock.advance(now + MIN)
    assert [event.action for event in events] == (["START"] if allowed else [])


def test_delay_never_repeats_start_and_clock_bounds_an_unconfirmed_session(site):
    guard, clock, events, states = site
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + 60 * SEC)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    clock.advance(FIVE + 179 * SEC)
    assert [e.action for e in events] == ["START"]
    assert states[0].phase == "starting"
    clock.advance(FIVE + 180 * SEC)
    assert [e.action for e in events] == ["START", "STOP", "CHECK"]
    assert events[1].at == FIVE + 180 * SEC
    assert events[0].session_id == events[1].session_id


def test_only_fresh_next_block_is_armed_and_idle_is_rechecked_at_start(site):
    guard, clock, events, states = site
    clock.advance(FIVE + 20 * SEC)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    assert not events
    clock.advance(FIVE + 5 * MIN)
    assert not events  # the original idle reading expired
    clock.advance(FIVE + 5 * MIN + 20 * SEC)
    guard.review(offer(clock.now()))
    clock.advance(FIVE + 9 * MIN)
    guard.observe(idle(clock.now()))
    clock.advance(FIVE + 10 * MIN)
    assert [e.at for e in events] == [FIVE + 10 * MIN]
    assert states[-1].phase == "starting"


def charging(now):
    return Feedback(reported_at=now, plugged=True, switch_on=True, power_w=6600)


def test_fresh_confirmed_charge_renews_once_then_expires_even_in_silence(site):
    guard, clock, events, states = site
    clock.advance(SEVEN - 10 * MIN)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    clock.advance(SEVEN - 9 * MIN)
    guard.observe(charging(clock.now()))
    clock.advance(SEVEN - 6 * MIN)
    guard.observe(charging(clock.now()))
    guard.review(offer(clock.now()))
    clock.advance(SEVEN - SEC)
    assert [e.action for e in events] == ["START"]
    guard.review(offer(clock.now(), ready_by_utc=(SEVEN + 60 * MIN).isoformat()))
    clock.advance(SEVEN)
    assert [e.action for e in events] == ["START", "STOP"]
    assert events[-1].at == SEVEN
    clock.advance(SEVEN + 3 * MIN)
    assert [e.action for e in events] == ["START", "STOP", "CHECK"]
    assert events[-1].reason == "stop_unconfirmed"


@pytest.mark.parametrize("phase", ["queued", "starting", "charging", "stopping"])
def test_manual_override_cancels_all_timers_and_survives_restart(site, phase):
    guard, clock, events, states = site
    guard.observe(idle(FIVE))
    if phase == "queued":
        clock.advance(FIVE + 20 * SEC)
    guard.review(offer(clock.now()))
    if phase == "charging":
        clock.advance(FIVE + MIN)
        guard.observe(charging(clock.now()))
    if phase == "stopping":
        clock.advance(FIVE + 3 * MIN)
    delayed_callbacks = list(clock.queue)
    guard.manual_override()
    before = list(events)
    for callback in delayed_callbacks:
        callback()
    guard = EVSession(
        clock=clock.now,
        schedule=clock.schedule,
        save=states.append,
        emit=events.append,
        restored=states[-1],
    )
    clock.advance(FIVE + 20 * MIN)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    clock.advance(SEVEN + MIN)
    assert events == before
    assert states[-1].phase == "manual"
    tomorrow = FIVE + timedelta(days=1)
    clock.advance(tomorrow)
    guard.observe(idle(tomorrow))
    guard.review(offer(tomorrow, ready_by_utc=(tomorrow + 120 * MIN).isoformat()))
    assert events[-1].action == "START" and events[-1].at == tomorrow


def test_cutoff_does_not_wait_for_confirmation_and_cannot_be_extended(site):
    guard, clock, events, _ = site
    clock.advance(SEVEN - 5 * MIN)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    # The feedback timer fires late because the host was suspended.
    clock.time = SEVEN
    late = list(clock.queue)[0]
    late()
    late()
    guard.review(offer(SEVEN, ready_by_utc=(SEVEN + 60 * MIN).isoformat()))
    assert [e.action for e in events] == ["START", "STOP", "CHECK"]
    assert events[1].at == SEVEN


def test_over_power_is_not_a_confirmation_or_a_retry(site):
    guard, clock, events, _ = site
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + SEC)
    guard.observe(Feedback(clock.now(), True, True, 7001))
    guard.review(offer(clock.now()))
    assert [e.action for e in events] == ["START", "STOP", "CHECK"]
    assert events[1].reason == "charger_over_limit"


@pytest.mark.parametrize(
    "update",
    [
        {"action": "EXPORT_BATTERY"},
        {"next_export_kwh": 0.2},
        {"next_ev_ac_kwh": 0},
        {"ev_soc_percent": 100},
        {"ev_soc_percent": None},
        {"ready_by_utc": (FIVE + MIN).isoformat()},
        {"blockers": ["unavailable"]},
        {"assumptions": {"charger_kw": 7.2, "ev_only": True}, "next_ev_ac_kwh": 0.6},
        {"next_interval_start_utc": (FIVE + MIN).isoformat()},
        {"assumptions": {"charger_kw": 6.6, "ev_only": False}},
    ],
)
def test_invalid_or_later_only_plan_never_starts(site, update):
    guard, clock, events, _ = site
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE, **update))
    clock.advance(SEVEN)
    assert not events


def test_stale_power_cannot_confirm_stop_and_restart(site):
    guard, clock, events, _ = site
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + MIN)
    guard.observe(charging(clock.now()))
    clock.advance(FIVE + 6 * MIN)
    guard.observe(idle(FIVE + 4 * MIN))
    guard.review(offer(clock.now()))
    clock.advance(SEVEN)
    assert [e.action for e in events] == ["START", "STOP", "CHECK"]


def test_failed_state_checkpoint_cannot_suppress_the_only_clock_stop():
    clock, events = Clock(), []

    def save(state):
        if state.phase == "stopping":
            raise OSError("storage unavailable")

    guard = EVSession(
        clock=clock.now, schedule=clock.schedule, save=save, emit=events.append
    )
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + MIN)
    guard.observe(charging(clock.now()))
    clock.advance(FIVE + 5 * MIN)
    assert [e.action for e in events] == ["START", "STOP", "CHECK"]
    assert events[-1].reason == "checkpoint_failed"


def test_start_is_journalled_before_callback_and_uncertain_restart_locks_out():
    clock, states = Clock(), []
    events = []

    def lost_delivery(event):
        assert states[-1].phase == "starting"
        assert states[-1].session_id == event.session_id
        events.append(event)
        raise TimeoutError

    guard = EVSession(
        clock=clock.now, schedule=clock.schedule, save=states.append, emit=lost_delivery
    )
    guard.observe(idle(FIVE))
    with pytest.raises(TimeoutError):
        guard.review(offer(FIVE))
    guard.review(offer(FIVE))
    recovered = EVSession(
        clock=clock.now,
        schedule=clock.schedule,
        save=states.append,
        emit=events.append,
        restored=states[-1],
    )
    recovered.observe(idle(FIVE))
    recovered.review(offer(FIVE))
    assert [e.action for e in events] == ["START", "CHECK"]


def test_false_idle_after_unknown_delivery_does_not_rearm_until_reconciled(site):
    guard, clock, events, states = site
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + 6 * MIN)
    guard.observe(idle(clock.now() + SEC))  # future-dated
    clock.advance(FIVE + 7 * MIN)
    guard.observe(idle(clock.now()))
    clock.advance(FIVE + 10 * MIN)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    assert [e.action for e in events].count("START") == 1
    assert states[-1].phase == "check"


def test_manual_stop_during_automatic_charge_suppresses_next_decision(site):
    guard, clock, events, states = site
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + 64 * SEC)
    guard.observe(charging(clock.now()))
    clock.advance(FIVE + 2 * MIN)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    clock.advance(SEVEN)
    assert states[-1].phase == "manual"
    assert [e.action for e in events] == ["START"]


def test_existing_manual_session_is_never_claimed_or_stopped(site):
    guard, clock, events, states = site
    guard.observe(charging(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + 4 * MIN)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    clock.advance(SEVEN)
    assert not events
    assert states[-1].phase == "manual"


def test_session_replay_fires_cutoff_when_feedback_stops():
    from energy_optimizer.ev_session_replay import replay_session

    at = SEVEN - 5 * MIN
    events = [
        {
            "at": at,
            "reading": {
                "reported_at": at,
                "plugged": True,
                "switch_on": False,
                "power_w": 0,
            },
        },
        {"at": at, "review": 0},
        {
            "at": at + MIN,
            "reading": {
                "reported_at": at + MIN,
                "plugged": True,
                "switch_on": True,
                "power_w": 6600,
            },
        },
    ]
    result = replay_session([offer(at)], events)
    assert result["no_command_issued"]
    assert [(e["at"], e["action"]) for e in result["events"]] == [
        (at.isoformat(), "START"),
        (SEVEN.isoformat(), "STOP"),
        ((SEVEN + 3 * MIN).isoformat(), "CHECK"),
    ]
    events.append({"at": SEVEN, "manual_override": True})
    assert [e["action"] for e in replay_session([offer(at)], events)["events"]] == [
        "START"
    ]


def test_wall_clock_host_restores_manual_lock_and_saves_before_delivery(tmp_path):
    import asyncio

    from energy_optimizer.ev_session import open_session

    async def run():
        log = tmp_path / "ev.json"
        clock = Clock()
        events = []
        session = open_session(log, emit=events.append, clock=clock.now)
        session.observe(idle(FIVE))
        session.review(offer(FIVE))
        assert log.exists() and "starting" in log.read_text()
        session.manual_override()
        resumed = open_session(log, emit=events.append, clock=clock.now)
        resumed.observe(idle(FIVE))
        resumed.review(offer(FIVE))
        assert resumed.state.phase == "manual"
        assert [e.action for e in events] == ["START"]
        log.write_text("{")
        with pytest.raises(ValueError):
            open_session(log, emit=events.append, clock=clock.now)

    asyncio.run(run())


def test_loss_of_contact_requests_operator_recovery_and_never_retries(site):
    guard, clock, events, states = site
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + MIN)
    guard.communication_lost()
    guard.communication_lost()
    assert [e.action for e in events] == ["START", "STOP", "CHECK"]
    assert events[-1].reason == "communication_lost"
    clock.advance(FIVE + 2 * MIN)
    guard.observe(idle(clock.now()))
    clock.advance(FIVE + 5 * MIN)
    guard.observe(idle(clock.now()))
    guard.review(offer(clock.now()))
    assert states[-1].phase == "check"
    assert [e.action for e in events].count("START") == 1


def test_loss_of_contact_cancels_scheduled_start_and_does_not_claim_manual(site):
    guard, clock, events, _ = site
    clock.advance(FIVE + MIN)
    guard.review(offer(clock.now()))
    guard.communication_lost()
    clock.advance(FIVE + 4 * MIN)
    guard.observe(idle(clock.now()))
    clock.advance(FIVE + 5 * MIN)
    assert not events
    guard.manual_override()
    guard.communication_lost()
    assert guard.state.phase == "manual" and not events


def test_late_confirmation_requests_one_new_review_not_a_second_start():
    clock, events, reviews = Clock(), [], []
    guard = EVSession(
        clock=clock.now,
        schedule=clock.schedule,
        save=lambda state: None,
        emit=events.append,
        reassess=reviews.append,
    )
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    clock.advance(FIVE + 20 * SEC)
    guard.review(offer(clock.now()))
    assert reviews == []
    clock.advance(FIVE + 72 * SEC)
    guard.observe(charging(clock.now()))
    guard.observe(charging(clock.now()))
    assert reviews == [clock.now()]
    guard.review(offer(clock.now()))
    clock.advance(FIVE + 4 * MIN)
    guard.observe(charging(clock.now()))
    clock.advance(FIVE + 10 * MIN)
    assert [e.action for e in events] == ["START", "STOP"]
    assert events[-1].at == FIVE + 10 * MIN


def test_pending_review_replayed_after_confirmation_cannot_extend(site):
    guard, clock, events, _ = site
    guard.observe(idle(FIVE))
    guard.review(offer(FIVE))
    pending = offer(FIVE + 20 * SEC)
    clock.advance(FIVE + MIN)
    guard.observe(charging(clock.now()))
    guard.review(pending)
    clock.advance(FIVE + 4 * MIN)
    guard.observe(charging(clock.now()))
    clock.advance(FIVE + 5 * MIN)
    assert [e.action for e in events] == ["START", "STOP"]


def test_real_loop_clock_fires_at_seven_with_no_final_poll(tmp_path):
    import asyncio

    from energy_optimizer.ev_session import open_session

    async def run():
        clock = Clock(SEVEN - 5 * MIN)
        events = []
        guard = open_session(tmp_path / "ev.json", emit=events.append, clock=clock.now)
        guard.observe(idle(clock.now()))
        guard.review(offer(clock.now()))
        clock.time += MIN
        guard.observe(charging(clock.now()))
        clock.time = SEVEN
        await asyncio.sleep(0)
        assert [(e.action, e.at) for e in events] == [
            ("START", SEVEN - 5 * MIN),
            ("STOP", SEVEN),
        ]
        assert events[1].reason == "daily_cutoff"
        guard.manual_override()

    asyncio.run(run())
