"""Public, offline charging planner scenarios. Times in UTC."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from energy_optimizer.charging import (
    ConcurrentCapacity,
    Frame,
    Interval,
    Ledger,
    Limits,
    MorningNeed,
    Vehicle,
    plan_charging,
)
from energy_optimizer.solar_guard import Discretionary

NOW = datetime(2026, 11, 14, 5, 55, tzinfo=UTC)
STEP = timedelta(minutes=5)
OPEN = Ledger(NOW.date())
SPENT = replace(OPEN, spent_aud=2.5, imported_kwh=20)


def frame(at=NOW, **kwargs):
    return replace(
        Frame(at, at, at, at + STEP, 26, 0, 0, 0.12, 0.03, True, ()), **kwargs
    )


def night(kw=2):
    return tuple(Interval(NOW + i * STEP, 0, 0, kw, 0.30, 0.05) for i in range(1, 157))


def test_extend_only_for_a_complete_forecast_that_reaches_the_floor():
    extra = Limits(exceptional_budget_aud=3.50)
    f = frame(intervals=night())
    assert plan_charging(f, SPENT).action == "HOLD"
    assert plan_charging(replace(f, intervals=night(1)), SPENT, extra).action == "HOLD"
    assert (
        plan_charging(replace(f, intervals=night()[:-1]), SPENT, extra).action == "HOLD"
    )
    tip = plan_charging(f, SPENT, extra)
    assert tip.action == "BATTERY"
    assert tip.ledger.spent_aud == pytest.approx(2.57)
    assert tip.exceptional_spend_aud == pytest.approx(0.07)
    assert tip.no_command_issued and not tip.execution_ready


def test_concurrent_recovery_includes_existing_site_demand_in_capacity_check():
    car = Vehicle(True, True, False, True, 20)
    # Site demand includes the EV. 8 kW site less 2 kW PV leaves 6 kW
    # previously served by storage. The 7.2 kW envelope leaves 1.2 kW.
    cap = ConcurrentCapacity(NOW, 6.6, 7.2, True)
    f = frame(vehicle=car, solar_kw=2, site_kw=8, concurrent=cap)
    r = plan_charging(f, OPEN)
    assert r.action == "BATTERY" and r.ev_ac_kwh == 0
    assert r.battery_ac_kwh == pytest.approx(0.1)
    assert r.additional_import_kwh == pytest.approx(0.6)
    assert r.cost_aud == pytest.approx(0.072)
    assert r.concurrent_recovery and r.no_command_issued
    assert (
        plan_charging(
            replace(f, concurrent=replace(cap, max_extra_import_kw=6)), OPEN
        ).action
        == "HOLD"
    )
    larger = replace(f, concurrent=replace(cap, max_extra_import_kw=10))
    assert plan_charging(larger, OPEN).additional_import_kwh == pytest.approx(10 / 12)


def test_reserve_for_planned_ev_energy_limits_topup_and_preserves_higher_floor():
    at = NOW - timedelta(hours=10)
    planned = MorningNeed(at, 3.8, True)
    # 15 kWh in storage, 8 reserved plus 2 for the house and 4 for the later EV.
    offer = Discretionary(6, 0, 2, 8)
    f = frame(at, battery_kwh=15, discretionary=offer, morning_need=planned)
    r = plan_charging(f, OPEN)
    assert r.discretionary.ev_ac_kwh == pytest.approx(0.95)
    assert r.later_ev_reserve_kwh == pytest.approx(4)
    assert r.discretionary.reserve_kwh == pytest.approx(12)
    assert r.discretionary.home_need_kwh == 2
    assert r.ev_ac_kwh == 0 and r.action == "HOLD"
    assert plan_charging(replace(f, battery_kwh=13), OPEN).discretionary.ev_ac_kwh == 0
    small = replace(f, morning_need=replace(planned, expected_ev_ac_kwh=3.49))
    assert plan_charging(small, OPEN).discretionary.ev_ac_kwh == 6


def test_early_review_expands_ev_only_and_applies_later_morning_reserve():
    four = NOW - timedelta(hours=11, minutes=55)
    offer = Discretionary(6, 0, 2, 8)
    f = frame(four, battery_kwh=15, discretionary=offer)
    prior = frame(four - STEP, discretionary=offer)
    assert plan_charging(prior, OPEN).discretionary.ev_ac_kwh == 0
    assert plan_charging(f, OPEN).discretionary.ev_ac_kwh == 6
    later = replace(f, morning_need=MorningNeed(four, 3.8, True))
    tip = plan_charging(later, OPEN)
    assert tip.later_ev_reserve_kwh == pytest.approx(4)
    assert tip.discretionary.ev_ac_kwh == pytest.approx(0.95)
    sale = Discretionary(0, 0.25, 2, 8)
    five = four + timedelta(hours=1)
    early = frame(five - STEP, discretionary=sale, export_rate=0.3)
    eligible = frame(five, discretionary=sale, export_rate=0.3)
    assert plan_charging(early, OPEN).discretionary.export_ac_kwh == 0
    assert plan_charging(eligible, OPEN).discretionary.export_ac_kwh == 0.25


def test_severe_threshold_can_include_a_five_point_forecast_buffer():
    # 26.8 kWh at 4 pm, then 22.8 kWh DC demand leaves 4 kWh (10%).
    f = frame(battery_kwh=26.8, intervals=night(22.8 * 0.95 / 13))
    extra = Limits(exceptional_budget_aud=3.50)
    assert plan_charging(f, SPENT, extra).action == "BATTERY"
    assert plan_charging(replace(f, battery_kwh=26.81), SPENT, extra).action == "HOLD"
    assert plan_charging(f, SPENT, replace(extra, severe_soc_pct=5)).action == "HOLD"
    last = plan_charging(f, replace(SPENT, spent_aud=3.49, imported_kwh=27), extra)
    assert last.ledger.spent_aud == pytest.approx(3.50)
    assert last.exceptional_spend_aud == pytest.approx(0.01)
    assert "severe_overnight_forecast" in last.reasons


def test_negative_import_does_not_restart_an_active_ev_or_oversubscribe_capacity():
    car = Vehicle(True, True, False, True, 20)
    cap = ConcurrentCapacity(NOW, 6.6, 8, True)
    f = frame(
        vehicle=car,
        solar_kw=1,
        site_kw=8,
        concurrent=cap,
        import_rate=-0.18,
        intervals=night(),
    )
    got = plan_charging(f, OPEN)
    assert got.action == "BATTERY" and got.concurrent_recovery
    assert got.ev_ac_kwh == 0 and got.battery_ac_kwh == pytest.approx(1 / 12)
    assert got.additional_import_kwh == pytest.approx(8 / 12)
    assert got.credit_aud == pytest.approx(0.12)


def test_no_second_battery_offer_when_charging_is_already_active():
    cap = ConcurrentCapacity(NOW, 6, 1, True)
    car = Vehicle(True, True, False, True, 4)
    offer = Discretionary(2, 3, 2, 4)
    f = frame(site_kw=7, vehicle=car, concurrent=cap, discretionary=offer)
    decision = plan_charging(f, OPEN)
    assert decision.action == "HOLD"
    assert decision.discretionary.export_ac_kwh == 0
    assert decision.discretionary.ev_ac_kwh == 0
    for bad in [
        None,
        replace(cap, ev_kw=7.1),
        replace(cap, ev_kw=0),
        replace(cap, verified=False),
        replace(cap, observed_at_utc=NOW - STEP),
        replace(cap, observed_at_utc=NOW + STEP),
        replace(cap, max_extra_import_kw=float("nan")),
    ]:
        assert plan_charging(replace(f, concurrent=bad), OPEN).action == "BLOCKED"
    for bad in [
        None,
        replace(car, manual=True),
        replace(car, pending=True),
        replace(car, fresh=False),
        replace(car, idle=True),
        replace(car, plugged=False),
    ]:
        assert plan_charging(replace(f, vehicle=bad), OPEN).action == "BLOCKED"


def test_verified_headroom_requires_current_site_load_as_well_as_ev_power():
    at = NOW + timedelta(minutes=2)
    cap = ConcurrentCapacity(at, 6.6, 9, True)
    f = frame(
        at,
        site_kw=8,
        observed_at_utc=NOW,
        vehicle=Vehicle(True, True, False, True, 2),
        concurrent=cap,
    )
    assert plan_charging(f, OPEN).action == "BLOCKED"
    fresh = replace(f, observed_at_utc=at)
    assert plan_charging(fresh, OPEN).battery_ac_kwh == pytest.approx(0.05)
    assert plan_charging(replace(fresh, household_kw=2), OPEN).action == "BLOCKED"


def test_later_charge_protects_a_fully_reserved_battery_and_respects_cutoff():
    at = NOW - timedelta(hours=10)
    need = MorningNeed(at, 3.5, True)
    f = frame(
        at, battery_kwh=40, discretionary=Discretionary(1, 1, 1, 40), morning_need=need
    )
    tip = plan_charging(f, OPEN)
    assert tip.discretionary.ev_ac_kwh == tip.discretionary.export_ac_kwh == 0
    for bad in [
        replace(need, verified=False),
        replace(need, observed_at_utc=at - 2 * STEP),
        replace(need, observed_at_utc=at + STEP),
        replace(need, expected_ev_ac_kwh=-1),
    ]:
        assert plan_charging(replace(f, morning_need=bad), OPEN).action == "BLOCKED"
    cutoff = at.replace(hour=21, minute=0)
    after = frame(
        cutoff,
        discretionary=Discretionary(1, 0, 1, 4),
        morning_need=replace(need, observed_at_utc=cutoff),
    )
    assert plan_charging(after, OPEN).discretionary.ev_ac_kwh == 0


def test_exception_stops_as_soon_as_the_overnight_projection_recovers():
    extra = Limits(exceptional_budget_aud=3.50)
    interval = Interval(NOW, 0, 0, 0, 0.12, 0.03)
    earlier = frame(NOW - STEP, intervals=(interval, *night()))
    bought = plan_charging(earlier, SPENT, extra)
    assert bought.ledger.spent_aud == pytest.approx(2.57)
    recovered = plan_charging(frame(intervals=night(1)), bought.ledger, extra)
    assert recovered.action == "HOLD" and recovered.ledger.spent_aud == pytest.approx(
        2.57
    )
    assert (
        plan_charging(frame(import_rate=0.1501, intervals=night()), SPENT, extra).action
        == "HOLD"
    )
    assert (
        plan_charging(
            frame(intervals=night()), replace(SPENT, imported_kwh=30), extra
        ).action
        == "HOLD"
    )
    assert (
        plan_charging(frame(intervals=night(), battery_kwh=34), SPENT, extra).action
        == "HOLD"
    )
    with pytest.raises(ValueError):
        Limits(exceptional_budget_aud=3.51)
