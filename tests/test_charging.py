"""Advisory-only charging policy contracts. All timestamps in these fixtures are UTC."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from energy_optimizer.charging import Frame, Interval, Ledger, Vehicle, plan_charging

FIVE = timedelta(minutes=5)
NOW = datetime(2026, 10, 14, 5, 55, tzinfo=UTC)  # 15:55 Brisbane
OPEN = Ledger(NOW.date())


def frame(at=NOW, **changes):
    return replace(
        Frame(at, at, at, at + FIVE, 30, 0, 0, 0.10, 0.04, True, ()), **changes
    )


def test_recovery_buys_only_the_remaining_budget_even_when_house_needs_energy():
    advice = plan_charging(frame(site_kw=1.2), Ledger(NOW.date(), spent_aud=2.46))
    assert advice.action == "BATTERY"
    assert advice.projected_soc_pct == pytest.approx(74.736842)
    assert advice.battery_ac_kwh == pytest.approx(0.30)
    assert advice.additional_import_kwh == pytest.approx(0.40)
    assert advice.ledger.spent_aud == pytest.approx(2.50)
    assert advice.ledger.armed
    assert advice.no_command_issued and not advice.execution_ready


@pytest.mark.parametrize(
    "rate,charge", [(0.15001, 0), (0.15, 0.2), (0.10, 0.2), (0, 0.2)]
)
def test_recovery_respects_absolute_price_and_daily_volume(rate, charge):
    advice = plan_charging(frame(import_rate=rate), replace(OPEN, imported_kwh=29.8))
    assert advice.battery_ac_kwh == pytest.approx(charge)
    assert advice.ledger.imported_kwh <= 30
    assert advice.action == ("BATTERY" if charge else "HOLD")


def test_forecast_and_latch_control_recovery_and_preserve_solar_room():
    sunny = Interval(NOW, 6, 2, 1, 0.10, 0.03)
    f = frame(NOW - FIVE, battery_kwh=33.9, intervals=(sunny,))
    hold = plan_charging(f, OPEN)
    assert hold.action == "HOLD" and not hold.ledger.armed
    assert hold.projected_soc_pct == pytest.approx(85.620833)
    active = replace(OPEN, armed=True)
    assert plan_charging(f, active).action == "BATTERY"
    taper = plan_charging(frame(battery_kwh=37.9), active)
    assert taper.battery_ac_kwh == pytest.approx(0.10526316)
    full = plan_charging(frame(battery_kwh=38), active)
    assert full.action == "HOLD" and not full.ledger.armed
    assert plan_charging(frame(NOW + FIVE), active).action == "HOLD"


def test_brief_or_unhealthy_quotes_cannot_reuse_spend_or_extend_a_slot():
    for f in (
        frame(healthy=False),
        frame(issued_at_utc=NOW + FIVE),
        frame(import_rate=float("nan")),
        frame(quote_end_utc=NOW),
        frame(observed_at_utc=NOW - FIVE),
        frame(manual=True),
        frame(NOW - FIVE),
        frame(issued_at_utc=NOW - 9 * FIVE),
    ):
        blocked = plan_charging(f, OPEN)
        assert blocked.action == "BLOCKED" and blocked.ledger.spent_aud == 0
    partial = frame(quote_end_utc=NOW + timedelta(minutes=2))
    got = plan_charging(partial, OPEN)
    assert got.battery_ac_kwh == pytest.approx(7 / 30)
    assert plan_charging(frame(), got.ledger).action == "BLOCKED"
    new = plan_charging(
        frame(NOW + timedelta(days=1)), replace(got.ledger, spent_aud=2.5)
    )
    assert new.ledger.spent_aud == pytest.approx(0.058333333)


def test_early_premium_requires_avoided_expense_unless_late_and_below_trigger():
    start = NOW - 36 * FIVE
    flat = tuple(Interval(start + i * FIVE, 0, 0, 0, 0.12, 0.03) for i in range(1, 37))
    pre = frame(start, battery_kwh=2, intervals=flat, import_rate=0.12)
    assert plan_charging(pre, OPEN).action == "HOLD"
    costly = Interval(NOW + FIVE, 0, 0, 8, 0.4, 0.02)
    yes = plan_charging(replace(pre, intervals=(*flat, costly)), OPEN)
    assert yes.action == "BATTERY" and yes.net_battery_value_aud > 0
    later = frame(start + FIVE, intervals=flat[1:], import_rate=0.12)
    assert plan_charging(later, OPEN).action == "BATTERY"
    assert (
        plan_charging(replace(later, battery_kwh=35), replace(OPEN, armed=True)).action
        == "HOLD"
    )
    cheaper = tuple(replace(i, import_rate=0.05) for i in flat)
    assert (
        plan_charging(
            replace(pre, battery_kwh=33, import_rate=0.1, intervals=cheaper), OPEN
        ).action
        == "HOLD"
    )


def test_negative_general_rate_prefers_car_and_counts_only_metered_increment():
    car = Vehicle(True, True, True, True, 12)
    offer = frame(solar_kw=3, battery_kwh=40, import_rate=-0.01, vehicle=car)
    got = plan_charging(offer, OPEN)
    assert got.action == "EV" and got.ev_ac_kwh == pytest.approx(7 / 12)
    assert got.additional_import_kwh == pytest.approx(4 / 12)
    assert got.credit_aud == pytest.approx(0.003333333333)
    assert got.cost_aud == 0
    assert (
        plan_charging(replace(offer, import_rate=0.1, export_rate=-0.5), OPEN).action
        == "HOLD"
    )
    taper = replace(offer, vehicle=replace(car, target_remaining_ac_kwh=0.05))
    assert plan_charging(taper, OPEN).ev_ac_kwh == pytest.approx(0.05)


def test_profitable_battery_purchase_waits_for_measured_ev_capacity():
    car = Vehicle(True, True, True, True, 12)
    later = Interval(NOW + FIVE, 0, 0, 8, 0.30, 0.04)
    offer = frame(battery_kwh=2, import_rate=-0.01, vehicle=car, intervals=(later,))
    start = plan_charging(offer, OPEN)
    assert start.action == "EV" and not start.concurrent_recovery
    assert start.ev_ac_kwh == pytest.approx(7 / 12)
    assert start.battery_ac_kwh == 0
    assert start.net_battery_value_aud is None
    assert start.credit_aud == pytest.approx(0.01 * 7 / 12)
    assert start.ledger.imported_kwh == pytest.approx(7 / 12)
    away = replace(offer, vehicle=replace(car, plugged=False, home=False))
    assert plan_charging(away, OPEN).action == "BATTERY"
    full = replace(offer, vehicle=replace(car, target_remaining_ac_kwh=0))
    assert plan_charging(replace(full, battery_kwh=35), OPEN).action == "HOLD"
    cheap = replace(offer, battery_kwh=35, import_rate=-0.11)
    assert plan_charging(cheap, OPEN).action == "EV"
    assert plan_charging(replace(cheap, vehicle=full.vehicle), OPEN).action == "BATTERY"
    assert plan_charging(replace(offer, battery_kwh=38), OPEN).action == "EV"


def test_slow_charger_manual_ownership_and_7am_stop_override_negative_prices():
    car = Vehicle(True, True, True, True, 12)
    for vehicle in (
        None,
        replace(car, fresh=False),
        replace(car, pending=True),
        replace(car, manual=True),
        replace(car, idle=False),
        replace(car, target_remaining_ac_kwh=float("nan")),
        replace(car, home=False),
    ):
        a = plan_charging(frame(import_rate=-0.25, vehicle=vehicle), OPEN)
        assert a.action == "BLOCKED" and not a.additional_import_kwh
    seven = NOW - timedelta(hours=8, minutes=55)
    end = frame(
        seven - FIVE, import_rate=-0.25, vehicle=car, quote_end_utc=seven + FIVE
    )
    assert plan_charging(end, OPEN).valid_until_utc == seven
    cutoff = frame(seven, import_rate=-0.25, vehicle=car)
    assert plan_charging(cutoff, OPEN).action == "HOLD"
    short = frame(
        import_rate=-0.25, vehicle=car, quote_end_utc=NOW + timedelta(seconds=5)
    )
    assert plan_charging(short, OPEN).action == "HOLD"


def test_flags_an_unreachable_85_percent_without_raising_price_or_budget():
    late = plan_charging(frame(battery_kwh=10, import_rate=0.15), OPEN)
    assert "85_percent_unreachable" in late.warnings
    assert late.action == "BATTERY"
    assert late.cost_aud == pytest.approx(0.0875)
    near = plan_charging(frame(battery_kwh=33.9, import_rate=0.15), OPEN)
    assert not near.warnings
    costly = plan_charging(frame(battery_kwh=33.9, import_rate=0.16), OPEN)
    assert costly.action == "HOLD" and "85_percent_unreachable" in costly.warnings


def test_partial_ev_target_does_not_net_later_pv_against_grid_energy():
    car = Vehicle(True, True, True, True, 0.05)
    f = frame(vehicle=car, import_rate=-0.05, solar_kw=3, battery_kwh=40)
    partial = plan_charging(f, OPEN)
    assert partial.additional_import_kwh == pytest.approx(0.02857142857)
    assert (partial.valid_until_utc - NOW).total_seconds() == pytest.approx(25.714286)
    limited = plan_charging(f, replace(OPEN, imported_kwh=29.98))
    assert limited.action == "HOLD" and limited.credit_aud == 0


def test_negative_offer_compares_to_actual_alternative_including_house_bypass():
    idle = Vehicle(False, False, True, True, 0)
    f = frame(
        site_kw=6,
        battery_kwh=10,
        vehicle=idle,
        import_rate=-0.08,
        intervals=(Interval(NOW + FIVE, 0, 0, 0, 0.25, 0.01),),
    )
    got = plan_charging(f, OPEN)
    assert got.action == "BATTERY" and got.additional_import_kwh == pytest.approx(
        10 / 12
    )
    assert got.net_battery_value_aud == pytest.approx(0.0413333333)
    car = Vehicle(True, True, True, True, 10)
    solar = replace(
        f, site_kw=0, solar_kw=3, battery_kwh=37.8, vehicle=car, import_rate=-0.20
    )
    charging = plan_charging(solar, OPEN)
    assert charging.action == "EV" and charging.battery_ac_kwh == 0
    assert charging.additional_import_kwh == pytest.approx(4 / 12)
