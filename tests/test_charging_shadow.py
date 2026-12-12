"""Synthetic repository rows only."""

import json
from copy import deepcopy
from datetime import UTC, datetime, time, timedelta

import pytest

from energy_optimizer.charging import SLOT, Ledger
from energy_optimizer.charging_shadow import charging_snapshot
from energy_optimizer.solar_headroom_replay import VehicleChargeTarget

NOW = datetime(2026, 12, 12, 5, 30, tzinfo=UTC)  # 15:30 Brisbane


def inputs(at=NOW):
    def price(rate):
        return [
            dict(
                start_time=at + timedelta(seconds=1),
                end_time=at + 6 * SLOT,
                per_kwh=rate,
                duration=30,
            )
        ]

    def sun(i):
        start = at + 6 * i * SLOT
        return dict(
            period_start_utc=start,
            period_end_utc=start + 6 * SLOT,
            estimate_kw=0,
            estimate10_kw=0,
        )

    obs = dict(
        slot_utc=at,
        observed_at_utc=at,
        telemetry_is_healthy=True,
        sign_convention_status="confirmed",
        price_is_healthy=True,
        solar_is_healthy=True,
        battery_energy_estimate_kwh=20,
        battery_soc_percent=50,
        pv_power_w=0,
        house_consumption_w=1000,
        amber_import_price_per_kwh=0.10,
        amber_export_price_per_kwh=0.02,
        amber_import_forecast_json=price(0.1),
        amber_export_forecast_json=price(0.02),
        solcast_today_kwh_json=dict(
            estimate_kwh=35, intervals=[sun(i) for i in range(17)]
        ),
        solcast_tomorrow_kwh_json=dict(
            estimate_kwh=36, intervals=[sun(i) for i in range(17, 27)]
        ),
        ev_plugged_in=False,
        ev_at_home=False,
        ev_vehicle_online=True,
        ev_charging_active=False,
        ev_telemetry_updated_at_utc=at,
        ev_telemetry_fresh=True,
        ignore_me="private marker",
    )
    run = dict(
        created_at_utc=at,
        forecast_type="baseline_household_load",
        metadata_json=dict(alignment_version="full_5m_v1"),
        points=[
            dict(
                period_start_utc=at + i * SLOT,
                period_end_utc=at + (i + 1) * SLOT,
                expected_value=2000,
                unit="W",
            )
            for i in range(1, 162)
        ],
    )
    return dict(
        observation=obs,
        forecast=run,
        created_at=at + timedelta(seconds=30),
        ledger=None,
    )


def test_persisted_forecast_is_read_only_and_ledger_is_indicative():
    args = inputs()
    original = deepcopy(args)
    tip, ledger = charging_snapshot(**args)
    assert args == original and "private marker" not in json.dumps(tip, allow_nan=False)
    assert tip["no_command_issued"] and not tip["execution_ready"]
    assert tip["action"] == "BATTERY" and "two_low_solar_days" in tip["solar_risks"]
    assert tip["reserve_kwh"] == 8
    assert tip["battery_ac_kwh"] == pytest.approx(7 * 4.5 / 60)
    assert tip["cost_aud"] == pytest.approx(0.06)
    assert ledger.spent_aud == pytest.approx(0.06)
    again, after = charging_snapshot(**dict(args, ledger=ledger))
    assert again["action"] == "BLOCKED" and after == ledger


def test_amber_forecast_cannot_override_current_price_or_trigger_harvest():
    args = inputs()
    obs = args["observation"]
    obs["amber_import_price_per_kwh"] = 0.16
    obs["amber_import_forecast_json"][0]["per_kwh"] = -0.05
    tip, _ = charging_snapshot(**args)
    assert tip["action"] == "HOLD" and tip["cost_aud"] == 0


def test_gap_keeps_budget_and_breaks_continuous_history():
    args = inputs()
    _, previous = charging_snapshot(**args)
    args["ledger"] = previous
    args["created_at"] = NOW + 2 * SLOT
    obs = args["observation"]
    obs.update(slot_utc=args["created_at"], observed_at_utc=args["created_at"])
    _, new = charging_snapshot(**args)
    assert len(new.history) == 1 and new.history[0].slot_utc == args["created_at"]
    assert new.spent_aud == pytest.approx(previous.spent_aud + 0.1 * 8 / 12)


def test_full_plugged_car_leaves_room_for_verified_afternoon_recovery():
    args = inputs()
    args["observation"].update(
        ev_plugged_in=True, ev_at_home=True, ev_vehicle_soc_percent=100
    )
    args["vehicle_target"] = VehicleChargeTarget(
        target_percent=100,
        usable_kwh=80,
        weekday_departure=time(7),
        weekend_departure=time(7),
    )
    tip, _ = charging_snapshot(**args)
    assert tip["action"] == "BATTERY" and tip["ev_ac_kwh"] == 0


def test_exception_requires_real_overnight_coverage():
    args = inputs()
    args["ledger"] = Ledger(NOW.date(), spent_aud=2.5, imported_kwh=23)
    first, _ = charging_snapshot(**args)
    assert first["exceptional_spend_aud"] == pytest.approx(0.06)
    del args["observation"]["solcast_tomorrow_kwh_json"]
    held, ledger = charging_snapshot(**args)
    assert held["action"] == "HOLD" and ledger.spent_aud == 2.5


def test_negative_price_selects_only_verified_idle_ev():
    args = inputs()
    obs = args["observation"]
    obs.update(
        ev_plugged_in=True,
        ev_at_home=True,
        ev_vehicle_soc_percent=80,
        amber_import_price_per_kwh=-0.15,
    )
    obs["amber_import_forecast_json"][0]["per_kwh"] = -0.15
    args["vehicle_target"] = VehicleChargeTarget(target_percent=100, usable_kwh=80)
    tip, _ = charging_snapshot(**args)
    assert tip["action"] == "EV" and tip["battery_ac_kwh"] == 0
    obs["ev_vehicle_soc_percent"] = None
    assert charging_snapshot(**args)[0]["action"] == "BLOCKED"


@pytest.mark.parametrize(
    "bad",
    [
        {"ev_plugged_in": None},
        {"ev_charging_active": True},
        {"ev_power_w": 6600},
        {"ev_telemetry_updated_at_utc": NOW - 4 * SLOT},
        {"solar_is_healthy": False},
        {"observed_at_utc": NOW + SLOT},
        {"price_is_healthy": False},
        {"battery_energy_estimate_kwh": 23},
        {"amber_import_price_per_kwh": float("nan")},
        {"reprocessed_at_utc": NOW},
        {"amber_import_forecast_json": []},
    ],
)
def test_unverified_input_cannot_create_advice(bad):
    args = inputs()
    args["observation"].update(bad)
    assert charging_snapshot(**args)[0]["action"] == "BLOCKED"


@pytest.mark.parametrize(
    "issue", ["future", "stale", "unsorted", "gap", "wrong_unit", "overlap"]
)
def test_invalid_forecast_cannot_create_advice(issue):
    args = inputs()
    run = args["forecast"]
    points = run["points"]
    if issue == "future":
        run["created_at_utc"] = NOW + SLOT
    if issue == "stale":
        run["created_at_utc"] = NOW - 10 * SLOT
    if issue == "unsorted":
        points[1], points[2] = points[2], points[1]
    if issue == "gap":
        del points[2]
    if issue == "wrong_unit":
        points[0]["unit"] = "kW"
    if issue == "overlap":
        prices = args["observation"]["amber_import_forecast_json"]
        prices.append(prices[0])
    assert charging_snapshot(**args)[0]["action"] == "BLOCKED"
