"""A delayed positive charger report can only extend a verified current slot."""

from copy import deepcopy
from datetime import time, timedelta

import pytest
from test_solar_headroom import START, STEP, reviewed, target_day

from energy_optimizer.solar_headroom_replay import VehicleChargeTarget, replay_headroom

TARGET = VehicleChargeTarget(
    target_percent=100,
    usable_kwh=80,
    weekday_departure=time(7),
    weekend_departure=time(7),
)


def packet(*, parent=False):
    if parent:
        value = target_day()
        # Real parent forecasts start 20 seconds after the slot boundary,
        # with the remaining partial interval supplied by the linked reserve.
        issued = START + timedelta(seconds=20)
        value["decision"]["created_at_utc"] = issued
        value["forecast"]["created_at_utc"] = issued
        value["forecast"]["points"].pop(0)
        value["reserve"].update(
            evaluation_timestamp_utc=issued,
            demand_forecast_json={
                "slot_decisions": [
                    {
                        "period_start_local": issued,
                        "period_end_local": START + STEP,
                        "estimated_power_kw": 1,
                    }
                ]
            },
        )
        source = value
        slot = START
    else:
        value = reviewed()
        source = value["review"]
        slot = START + STEP
    source["observation"].update(ev_vehicle_soc_percent=76, ev_ready_by_local=None)
    source["charger_reading"] = {}
    now = slot + timedelta(seconds=90)
    proof = dict(
        battery_soc_percent=45,
        pv_power_w=50,
        house_consumption_w=7650,
        ev_power_w=6600,
        ev_soc_percent=77,
        ev_telemetry_updated_at_utc=slot + timedelta(seconds=70),
        reported_at_utc=now - timedelta(seconds=5),
    )
    return value, dict(
        charger_kw=7,
        vehicle_target=TARGET,
        ev_only=True,
        confirmed_ev=proof,
        confirmed_at=now,
    )


@pytest.mark.parametrize(
    "status", ["insufficient_data", "provisional", "poor", "degraded"]
)
def test_ev_confirmation_keeps_station_proof_and_ignores_calibration_score(status):
    value, kwargs = packet(parent=True)
    cal = value["decision"]["input_snapshot_json"]["calibration"]
    cal.update(status=status, independent_evidence_sufficient=False)
    plan = replay_headroom(value, **kwargs)
    assert plan["confirmed_ev_only"]
    assert plan["next_ev_ac_kwh"] == pytest.approx(7 / 12)
    assert plan["provenance"]["calibration"]["status"] == status
    kwargs["confirmed_ev"]["ev_power_w"] = 0
    blocked = replay_headroom(value, **kwargs)
    assert blocked["action"] == "HOLD"
    assert blocked["next_ev_ac_kwh"] == 0


@pytest.mark.parametrize("parent", [True, False])
@pytest.mark.parametrize(("hour", "weight"), [(4, 0.9), (5, 1.0)])
def test_fresh_positive_report_reslices_only_unelapsed_time_and_preserves_source(
    parent,
    monkeypatch,
    hour,
    weight,
):
    start = START + timedelta(hours=hour - 5)
    monkeypatch.setattr("test_solar_headroom.START", start)
    monkeypatch.setattr(__name__ + ".START", start)
    value, kwargs = packet(parent=parent)
    if hour == 4 and not parent:
        # The shifted fixture now has direct solar before 07:00. Use the full
        # target so a later solar block cannot satisfy the entire small request.
        value["review"]["observation"]["ev_energy_required_kwh"] = None
    before = deepcopy((value, kwargs))
    plan = replay_headroom(value, **kwargs)
    assert plan["blockers"] == []
    assert plan["confirmed_ev_only"] is True
    assert plan["assumptions"]["refill_p50_weight"] == weight
    assert plan["action"] == "CHARGE_EV"
    assert plan["next_export_kwh"] == 0
    assert plan["next_ev_ac_kwh"] == pytest.approx(7 / 12)
    assert plan["created_at_utc"] == kwargs["confirmed_at"].isoformat()
    assert plan["initial_energy_kwh"] == 18
    assert plan["ev_soc_percent"] == 77
    assert plan["ongoing_ac_kwh"] == pytest.approx(7 * 210 / 3600)
    assert plan["ev_telemetry_allowance_kwh"] == pytest.approx(7 * 20 / 3600)
    assert plan["provenance"]["charger_power_w"] == 6600
    assert (
        plan["provenance"]["charger_reported_at_utc"]
        == kwargs["confirmed_ev"]["reported_at_utc"].isoformat()
    )
    assert (value, kwargs) == before
    assert (
        replay_headroom(value, charger_kw=7, ev_only=True, vehicle_target=TARGET)[
            "action"
        ]
        == "HOLD"
    )


@pytest.mark.parametrize("parent", [True, False])
def test_coordinator_can_replay_the_actual_frozen_packet_without_io(parent):
    from types import SimpleNamespace

    from energy_optimizer.forecast_operations import (
        ForecastCoordinator,
        ForecastOperationsConfig,
    )
    from energy_optimizer.home_assistant_app import AppHealth
    from energy_optimizer.shadow_decisioning import ShadowDecisionConfig

    value, kwargs = packet(parent=parent)
    origin = value["decision"] if parent else value["review"]
    source = value if parent else value["review"]
    health = AppHealth(900)
    delivered = []
    health.set_headroom_consumer(delivered.append, lambda now: {})
    health.record_success(SimpleNamespace(slot_utc=source["observation"]["slot_utc"]))
    health.record_headroom_review(
        42, origin["created_at_utc"], {"action": "HOLD"}, confirmation_source=value
    )
    coordinator = ForecastCoordinator(
        collector_config=SimpleNamespace(),
        repository_factory=lambda: pytest.fail("unexpected external access"),
        operations_config=ForecastOperationsConfig(
            enabled=True,
            solar_headroom_enabled=True,
            solar_headroom_charger_kw=7,
            vehicle_target=TARGET,
        ),
        shadow_config=ShadowDecisionConfig(enabled=True),
        health=health,
    )
    value["reserve"]["id"] = 99
    result = coordinator.review_confirmed_ev(
        kwargs["confirmed_at"], kwargs["confirmed_ev"]
    )
    assert result["confirmed_ev_only"] is True
    assert result["next_ev_ac_kwh"] == pytest.approx(7 / 12)
    assert delivered == [{"action": "HOLD"}]


def assert_hold(value, kwargs):
    result = replay_headroom(value, **kwargs)
    assert result["action"] == "HOLD"
    assert result["blockers"]
    assert result["next_ev_ac_kwh"] == result["next_export_kwh"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"ev_only": False},
        {"vehicle_target": None},
        {"confirmed_at": None},
        {"confirmed_ev": None},
        {"confirmed_at": START + STEP + timedelta(seconds=20)},
        {"confirmed_at": START + 2 * STEP},
        {"charger_kw": 7.5},
    ],
)
def test_continuation_requires_owned_same_slot_ev_only_contract(bad):
    value, kwargs = packet()
    assert_hold(value, kwargs | bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"ev_power_w": 0},
        {"ev_power_w": True},
        {"ev_power_w": 7001},
        {"ev_power_w": float("nan")},
        {"house_consumption_w": 6000},
        {"house_consumption_w": None},
        {"pv_power_w": -10},
        {"ev_soc_percent": None},
        {"ev_soc_percent": 100},
        {"ev_soc_percent": 101},
        {"battery_soc_percent": 101},
        {"battery_soc_percent": 2},
        {"reported_at_utc": START + STEP},
        {"reported_at_utc": START + STEP + timedelta(seconds=91)},
        {"ev_telemetry_updated_at_utc": START},
        {"ev_telemetry_updated_at_utc": START + STEP + timedelta(seconds=91)},
    ],
)
def test_inconsistent_or_insufficient_new_evidence_stops_renewal(bad):
    value, kwargs = packet()
    kwargs["confirmed_ev"].update(bad)
    assert_hold(value, kwargs)


def test_prior_fresh_power_cannot_be_reused_later_in_the_slot():
    value, kwargs = packet()
    kwargs["confirmed_at"] = kwargs["confirmed_ev"]["reported_at_utc"] + timedelta(
        seconds=121
    )
    assert_hold(value, kwargs)


@pytest.mark.parametrize(
    "bad",
    [
        {"ev_at_home": False},
        {"ev_telemetry_fresh": False},
        {"ev_vehicle_online": False},
        {"ev_plugged_in": False},
        {"ev_charging_active": None},
        {"ev_vehicle_soc_percent": None},
        {"ev_telemetry_updated_at_utc": START + 2 * STEP},
        {"ev_vehicle_soc_percent": 100},
        {"telemetry_is_healthy": False},
        {"battery_energy_estimate_kwh": 20},
        {"health_domains_json": {}},
        {"observed_at_utc": START + 2 * STEP},
    ],
)
def test_fresh_confirmation_cannot_replace_unverified_collector_state(bad):
    value, kwargs = packet()
    value["review"]["observation"].update(bad)
    assert_hold(value, kwargs)


def test_parent_linkage_and_history_cutoff_remain_mandatory():
    value, kwargs = packet()
    value["reserve"]["forecast_run_id"] = 42
    assert_hold(value, kwargs)
    value, kwargs = packet()
    value["review"]["recent_observations"] = [{"observed_at_utc": START + 2 * STEP}]
    assert_hold(value, kwargs)


def test_recheck_uses_direct_evidence_when_vehicle_reports_charging_before_station():
    value, kwargs = packet()
    value["review"]["observation"].update(ev_charging_active=True, ev_power_w=None)
    value["review"]["charger_reading"] = dict(
        slot_utc=START + STEP, power=0, unit="W", last_reported=START
    )
    assert replay_headroom(value, **kwargs)["next_ev_ac_kwh"] == pytest.approx(7 / 12)
