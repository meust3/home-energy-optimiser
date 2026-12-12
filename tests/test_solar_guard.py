"""Solar stress rules through the public five-minute planner."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from energy_optimizer.charging import Frame, Interval, Ledger, Vehicle, plan_charging
from energy_optimizer.solar_guard import Discretionary, SolarPair

NOW = datetime(2026, 11, 14, 5, 0, tzinfo=UTC)  # 15:00 Brisbane
SLOT = timedelta(minutes=5)
OPEN = Ledger(NOW.date())


def frame(at=NOW, *, solar=4, rate=0.10, **kw):
    intervals = tuple(
        Interval(at + i * SLOT, solar, solar, 4 / 1.2, 0.09, 0.01)
        for i in range(1, 1 + int((NOW + 11 * SLOT - at) / SLOT))
    )
    return replace(
        Frame(at, at, at, at + SLOT, 33.9, 4, 4, rate, 0.01, True, intervals), **kw
    )


def test_downgrade_compares_identical_intervals_and_buys_instead_of_waiting():
    prev = plan_charging(frame(NOW - SLOT, solar=5), OPEN)
    assert plan_charging(frame(), OPEN).action == "HOLD"
    advice = plan_charging(frame(), prev.ledger)
    assert advice.action == "BATTERY"
    assert "solar_downgrade" in advice.solar_risks
    assert advice.cost_aud == pytest.approx(0.0583333333)
    stable = plan_charging(frame(NOW - SLOT), OPEN)
    assert plan_charging(frame(), stable.ledger).action == "HOLD"


def thirty_minutes(solar, load, missing=None):
    ledger = OPEN
    for i in range(7, 0, -1):
        if i == missing:
            continue
        f = frame(NOW - i * SLOT, solar_kw=solar, site_kw=load, household_kw=load)
        ledger = plan_charging(f, ledger).ledger
    return plan_charging(frame(), ledger)


def test_solar_shortfall_uses_six_completed_slots_and_previously_issued_forecasts():
    low = thirty_minutes(2.79, 3)
    assert low.action == "BATTERY"
    assert "solar_below_70_percent" in low.solar_risks
    assert not thirty_minutes(2.8, 3).solar_risks
    assert not thirty_minutes(2.5, 3, missing=3).solar_risks


def test_material_household_excess_requires_30_percent_and_half_a_kwh():
    assert "household_above_forecast" in thirty_minutes(4, 4.4).solar_risks
    assert not thirty_minutes(4, 4.2).solar_risks
    ledger = OPEN
    for i in range(7, 0, -1):
        stamp = NOW - i * SLOT
        # Total site demand includes an unknown EV contribution.
        ledger = plan_charging(frame(stamp, site_kw=9), ledger).ledger
    assert not plan_charging(frame(), ledger).solar_risks


def test_low_pair_requires_two_fresh_full_day_forecasts_and_does_not_waive_caps():
    pair = SolarPair(NOW, 35, 36, True)
    f = frame(solar_pair=pair)
    result = plan_charging(f, OPEN)
    assert result.action == "BATTERY" and "two_low_solar_days" in result.solar_risks
    assert result.reserve_kwh == 8
    assert result.ledger.protect_until_utc == datetime(2026, 11, 14, 21, tzinfo=UTC)
    for bad in [
        replace(pair, tomorrow_kwh=40),
        replace(pair, today_kwh=80),
        replace(pair, healthy=False),
        replace(pair, observed_at_utc=NOW + SLOT),
        replace(pair, observed_at_utc=NOW - 9 * SLOT),
    ]:
        advice = plan_charging(replace(f, solar_pair=bad), OPEN)
        assert advice.action == "HOLD" and not advice.solar_risks
    assert plan_charging(replace(f, import_rate=0.151), OPEN).action == "HOLD"
    assert plan_charging(f, replace(OPEN, spent_aud=2.5)).action == "HOLD"
    assert plan_charging(f, replace(OPEN, imported_kwh=30)).action == "HOLD"
    assert plan_charging(replace(f, battery_kwh=38), OPEN).action == "HOLD"


def test_pair_protects_household_through_midnight_without_forcing_ev_or_export():
    proposal = Discretionary(6, 2, 3, 2)
    start = plan_charging(frame(solar_pair=SolarPair(NOW, 30, 35, True)), OPEN)
    evening = NOW + timedelta(hours=5)
    guarded = plan_charging(
        frame(evening, discretionary=replace(proposal, ev_ac_kwh=0)), start.ledger
    )
    assert guarded.discretionary.export_ac_kwh == 0
    assert guarded.discretionary.reserve_kwh == 8
    morning = NOW + timedelta(hours=14)
    f = frame(morning, battery_kwh=13, discretionary=proposal)
    tip = plan_charging(f, guarded.ledger)
    assert tip.discretionary.ev_ac_kwh == pytest.approx(1.9)
    assert tip.discretionary.export_ac_kwh == 0
    assert tip.ledger.spent_aud == 0 and tip.ledger.imported_kwh == 0
    assert tip.action == "HOLD" and tip.ev_ac_kwh == 0
    higher = replace(f, discretionary=replace(proposal, reserve_kwh=11))
    assert plan_charging(higher, guarded.ledger).discretionary.ev_ac_kwh == 0
    released = plan_charging(frame(morning + timedelta(hours=2)), tip.ledger)
    assert released.ledger.protect_until_utc is None and not released.solar_risks


def test_poor_weather_cannot_accelerate_an_uneconomic_premium():
    f = frame(rate=0.12, solar_pair=SolarPair(NOW, 30, 30, True))
    flat = tuple(replace(s, import_rate=0.11) for s in f.intervals)
    waiting = plan_charging(replace(f, intervals=flat), OPEN)
    assert waiting.reasons == ("sufficient_cheaper_capacity",)
    assert waiting.action == "HOLD"
    # No cheaper alternative left. Existing late fallback can still buy.
    assert (
        plan_charging(
            replace(f, intervals=tuple(replace(s, import_rate=0.12) for s in flat)),
            OPEN,
        ).action
        == "BATTERY"
    )
    cheap = replace(f, import_rate=0.10)
    assert plan_charging(cheap, OPEN).action == "BATTERY"


def test_planner_blocks_bad_resume_state_instead_of_trusting_future_readings():
    previous = plan_charging(frame(NOW - SLOT), OPEN).ledger
    ahead = replace(previous.history[0], slot_utc=NOW + SLOT)
    for state in [
        replace(previous, protect_until_utc=NOW.replace(tzinfo=None)),
        replace(previous, history=(ahead,)),
        replace(previous, history=(previous.history[0],) * 8),
    ]:
        assert plan_charging(frame(), state).action == "BLOCKED"


def test_expiring_protection_cannot_reopen_a_battery_ev_offer_at_seven():
    prev = plan_charging(frame(solar_pair=SolarPair(NOW, 30, 35, True)), OPEN)
    proposal = Discretionary(6, 0, 3, 2)
    cutoff = NOW + timedelta(hours=16)
    tip = plan_charging(frame(cutoff, discretionary=proposal), prev.ledger)
    assert tip.ledger.protect_until_utc is None
    assert tip.discretionary.ev_ac_kwh == 0


def test_negative_import_remains_ev_first_during_protection():
    f = frame(
        rate=-0.12,
        solar_pair=SolarPair(NOW, 35, 34, True),
        vehicle=Vehicle(True, True, True, True, 6),
        discretionary=Discretionary(6, 2, 3, 2),
    )
    tip = plan_charging(f, OPEN)
    assert tip.ev_ac_kwh == pytest.approx(7 / 12)
    assert tip.discretionary.ev_ac_kwh == tip.discretionary.export_ac_kwh == 0
    assert tip.reserve_kwh == 8 and tip.no_command_issued


def test_recovering_forecast_releases_protection_and_keeps_deep_discount():
    pair = SolarPair(NOW - SLOT, 39, 36, True)
    prev = plan_charging(frame(NOW - SLOT, solar_pair=pair), OPEN)
    assert prev.brought_forward
    recovered = plan_charging(
        frame(solar_pair=SolarPair(NOW, 42, 36, True)), prev.ledger
    )
    assert recovered.ledger.protect_until_utc is None
    assert recovered.action == "HOLD" and not recovered.solar_risks
    cheaper = tuple(replace(i, import_rate=0.079) for i in frame().intervals)
    tip = plan_charging(frame(intervals=cheaper), prev.ledger)
    assert tip.action == "HOLD" and tip.solar_risks and not tip.brought_forward
