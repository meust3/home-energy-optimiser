"""Synthetic event snapshots only. No credentials or external I/O."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from energy_optimizer import entity_ids as ids
from energy_optimizer.ev_ha_site import SiteEvidence
from energy_optimizer.ev_session import Feedback

NOW = datetime(2026, 12, 11, 19, 30, tzinfo=UTC)
POWER = "sensor.ev_charger_lab_charging_power"
SWITCH = "switch.ev_charger_lab_start_charging"
PLUG = "sensor.ev_charger_lab_plug"
LIMIT = "number.ev_charger_lab_output_power_limit"
PLAN = {
    "assumptions": {"capacity_kwh": 40, "charger_kw": 7, "discharge_efficiency": 0.95},
    "reserve_kwh": 2,
    "morning_required_kwh": 2,
    "ev_target_percent": 100,
}


def event(entity, value, unit=None, *, at=NOW):
    return {
        "entity_id": entity,
        "state": value,
        "attributes": {"unit_of_measurement": unit},
        "last_reported": at.isoformat(),
        "last_updated": at.isoformat(),
    }


@pytest.fixture
def site():
    return make_site()


def make_site(*, runtime=True, discharge=9999):
    options = SimpleNamespace(
        ev_chart_charger_prefix="sensor.ev_charger_lab",
        ev_guard_charger_switch=SWITCH,
        ev_location_entity="device_tracker.vehicle",
        ev_home_state="home",
        ev_charging_entity="binary_sensor.charging",
        ev_online_entity="binary_sensor.online",
        ev_plugged_entity="binary_sensor.plug",
        ev_soc_entity="sensor.soc",
        ev_telemetry_updated_entity="sensor.vehicle_time",
        ev_telemetry_stale_seconds=900,
        ev_target_percent=100,
        shadow_max_discharge_power_w=discharge,
        goodwe_soc_timestamp_enabled=runtime,
        solar_headroom_charger_kw=7,
        shadow_discharge_efficiency=0.95,
        maximum_plausible_pv_power_w=20000,
        timezone="Australia/Brisbane",
        ev_vehicle_enabled=True,
    )
    evidence = SiteEvidence(options)
    states = [
        (POWER, "0", "kW"),
        (SWITCH, "off"),
        (PLUG, "connected"),
        ("sensor.ev_charger_lab_status", "available"),
        (LIMIT, "7", "kW"),
        ("switch.ev_charger_lab_plug_and_charge", "off"),
        ("select.ev_charger_lab_charge_mode", "fast"),
        ("input_boolean.fast_export", "off"),
        ("input_boolean.price_limited_charge_owned", "off"),
        ("input_boolean.price_limited_charge_fault", "off"),
        ("switch.outside_back_goodwe_inverter_fast_charging_switch", "off"),
        ("select.outside_back_goodwe_inverter_ems_mode", "auto"),
        (ids.GOODWE_HOUSE_CONSUMPTION, "2500", "W"),
        (ids.GOODWE_PV_POWER, "0.1", "kW"),
        (ids.GOODWE_BATTERY_SOC, "20", "%"),
        (ids.GOODWE_TIMESTAMP, "2026-12-12 05:29:50"),
        ("device_tracker.vehicle", "home"),
        ("binary_sensor.charging", "off"),
        ("binary_sensor.online", "on"),
        ("binary_sensor.plug", "on"),
        ("sensor.soc", "76", "%"),
        ("sensor.vehicle_time", NOW.isoformat()),
    ]
    if not runtime:
        states = [row for row in states if row[0] != ids.GOODWE_TIMESTAMP]
    assert evidence.watched == {row[0] for row in states}
    for row in states:
        evidence.update(event(*row))
    return evidence


def test_site_permits_one_full_block_above_reserve(site):
    assert site.start_blocker(NOW, PLAN) is None
    assert site.feedback(NOW) == Feedback(NOW, True, False, 0)
    site.update(event(ids.GOODWE_BATTERY_SOC, "7", "%"))
    assert site.start_blocker(NOW, PLAN)
    site.update(event(ids.GOODWE_BATTERY_SOC, "8", "%"))
    assert site.start_blocker(NOW, PLAN) is None


def test_site_keeps_household_cover_through_solar_takeover(site):
    # At 20% we have 8 kWh. The 2 kWh floor alone would allow this block.
    plan = PLAN | {"morning_required_kwh": 7.5}
    assert site.start_blocker(NOW, plan) == "battery_reserve_insufficient"
    assert site.pending_blocker(NOW, plan) == "battery_reserve_insufficient"
    site.update(event(SWITCH, "on"))
    site.update(event(POWER, "6.6", "kW"))
    site.update(event("sensor.ev_charger_lab_status", "charging"))
    site.update(event(ids.GOODWE_HOUSE_CONSUMPTION, "9100", "W"))
    assert site.running_blocker(NOW, plan) == "battery_reserve_insufficient"
    assert site.running_blocker(NOW, PLAN) is None


@pytest.mark.parametrize("pending", [False, True])
def test_only_monitoring_can_use_remaining_time_above_household_cover(site, pending):
    now = NOW + timedelta(seconds=90)
    until = NOW + timedelta(minutes=5)
    plan = PLAN | {"morning_required_kwh": 7.41}
    # At 20% charge only 0.59 kWh remains above cover. That covers the last
    # 210 seconds of this interval, but a new full interval cannot be offered.
    assert site.start_blocker(now, plan) == "battery_reserve_insufficient"
    site.update(event(SWITCH, "on"))
    if pending:
        assert site.pending_blocker(now, plan) == "battery_reserve_insufficient"
    else:
        site.update(event(POWER, "6.6", "kW"))
        site.update(event("sensor.ev_charger_lab_status", "charging"))
        site.update(event(ids.GOODWE_HOUSE_CONSUMPTION, "9100", "W"))
        assert site.running_blocker(now, plan) == "battery_reserve_insufficient"
        assert site.confirmed_evidence(now, plan) == {}
    assert site.periodic_blocker(now, plan, until=until, pending=pending) is None
    for stricter in ({"reserve_kwh": 7.41}, {"morning_required_kwh": 7.9}):
        assert (
            site.periodic_blocker(now, plan | stricter, until=until, pending=pending)
            == "battery_reserve_insufficient"
        )
    assert (
        site.periodic_blocker(
            NOW + timedelta(seconds=121), plan, until=until, pending=pending
        )
        == "charger_feedback_invalid"
    )


@pytest.mark.parametrize(
    "until",
    [
        None,
        NOW,
        NOW - timedelta(seconds=1),
        NOW + timedelta(seconds=301),
        NOW + timedelta(minutes=1),
        NOW.replace(tzinfo=None),
    ],
)
def test_periodic_check_rejects_an_invalid_owned_interval(site, until):
    assert site.periodic_blocker(NOW, PLAN, until=until, pending=True)


def test_low_solar_protection_can_only_raise_the_required_energy(site):
    site.update(event(ids.GOODWE_BATTERY_SOC, "24", "%"))
    ordinary = PLAN | {"morning_required_kwh": 3, "household_draw_kwh": 1}
    assert site.start_blocker(NOW, ordinary) is None
    protected = ordinary | {"two_low_solar_days": True}
    assert site.start_blocker(NOW, protected) == "battery_reserve_insufficient"
    site.update(event(ids.GOODWE_BATTERY_SOC, "30", "%"))
    assert site.start_blocker(NOW, protected) is None


def test_low_solar_floor_still_requires_a_full_block_during_monitoring(site):
    now = NOW + timedelta(seconds=90)
    until = NOW + timedelta(minutes=5)
    plan = PLAN | {"two_low_solar_days": True, "household_draw_kwh": 0}
    site.update(event(ids.GOODWE_BATTERY_SOC, "21.25", "%"))
    # 8.5 kWh would cover the remaining 210 seconds above 20%, but not 300.
    assert (
        site.periodic_blocker(now, plan, until=until, pending=True)
        == "battery_reserve_insufficient"
    )
    site.update(event(ids.GOODWE_BATTERY_SOC, "30", "%"))
    for key in ("reserve_kwh", "morning_required_kwh", "household_draw_kwh"):
        assert (
            site.periodic_blocker(now, plan | {key: -1}, until=until, pending=True)
            == "battery_assumptions_invalid"
        )


@pytest.mark.parametrize(
    "veto",
    [
        ("input_boolean.fast_export", "on"),
        (ids.GOODWE_BATTERY_SOC, "5", "%"),
        ("sensor.ev_charger_lab_status", "fault"),
        ("device_tracker.vehicle", "away"),
        (ids.GOODWE_HOUSE_CONSUMPTION, "10500", "W"),
        (LIMIT, "8", "kW"),
    ],
)
def test_pending_start_checks_hard_limits_while_waiting_for_power(site, veto):
    site.update(event(SWITCH, "on"))
    site.update(event(ids.GOODWE_HOUSE_CONSUMPTION, "8400", "W"))
    assert not site.pending_blocker(NOW, PLAN)
    site.update(event(*veto))
    assert site.pending_blocker(NOW, PLAN)


def test_distinct_pv_adjusted_discharge_limit_and_total_ac_limit():
    site = make_site(discharge=9300)
    assert site.start_blocker(NOW, PLAN)
    site.update(event(ids.GOODWE_PV_POWER, "200", "W"))
    assert site.start_blocker(NOW, PLAN) is None
    site.update(event(ids.GOODWE_PV_POWER, "2200", "W"))
    site.update(event(ids.GOODWE_HOUSE_CONSUMPTION, "3000", "W"))
    assert site.start_blocker(NOW, PLAN)


def test_stable_settings_and_unchanged_coordinator_values_are_not_power_reports(site):
    old = NOW - timedelta(hours=4)
    for row in [
        (LIMIT, "7", "kW"),
        ("select.ev_charger_lab_charge_mode", "fast"),
        ("switch.ev_charger_lab_plug_and_charge", "off"),
        ("select.outside_back_goodwe_inverter_ems_mode", "auto"),
        ("switch.outside_back_goodwe_inverter_fast_charging_switch", "off"),
        ("input_boolean.fast_export", "off"),
        (ids.GOODWE_BATTERY_SOC, "20", "%"),
        ("sensor.soc", "75", "%"),
        ("binary_sensor.online", "on"),
        ("device_tracker.vehicle", "Home"),
    ]:
        site.update(event(*row, at=old))
    assert site.start_blocker(NOW, PLAN) is None
    site.update(event("sensor.vehicle_time", old.isoformat()))
    assert site.start_blocker(NOW, PLAN)


def test_fresh_soc_required_independently_when_runtime_disabled():
    site = make_site(runtime=False)
    assert site.start_blocker(NOW, PLAN) is None
    site.update(event(ids.GOODWE_BATTERY_SOC, "20", "%", at=NOW - timedelta(minutes=6)))
    site.update(event(ids.GOODWE_TIMESTAMP, NOW.isoformat()))
    assert site.start_blocker(NOW, PLAN)


@pytest.mark.parametrize(
    "change",
    [
        (POWER, "0.1", "W"),
        (PLUG, "disconnected"),
        (SWITCH, "on"),
        ("sensor.ev_charger_lab_status", "offline"),
        (LIMIT, "7.1", "kW"),
        (LIMIT, "7", "W"),
        (LIMIT, "NaN", "kW"),
        (LIMIT, "0", "kW"),
        ("switch.ev_charger_lab_plug_and_charge", "on"),
        ("select.ev_charger_lab_charge_mode", "solar"),
        ("input_boolean.fast_export", "on"),
        ("input_boolean.price_limited_charge_owned", "on"),
        ("input_boolean.price_limited_charge_fault", "on"),
        ("switch.outside_back_goodwe_inverter_fast_charging_switch", "on"),
        ("select.outside_back_goodwe_inverter_ems_mode", "export_ac"),
        (ids.GOODWE_HOUSE_CONSUMPTION, "3000", "W"),
        (ids.GOODWE_PV_POWER, "-10", "W"),
        (ids.GOODWE_PV_POWER, "21", "kW"),
        (ids.GOODWE_PV_POWER, "NaN", "kW"),
        (ids.GOODWE_BATTERY_SOC, "101", "%"),
        (ids.GOODWE_BATTERY_SOC, "80", "W"),
        (ids.GOODWE_TIMESTAMP, "2026-12-12 05:27:59"),
        (ids.GOODWE_TIMESTAMP, "2026-12-12 05:30:01"),
        ("device_tracker.vehicle", "away"),
        ("binary_sensor.charging", "on"),
        ("binary_sensor.online", "off"),
        ("binary_sensor.plug", "off"),
        ("sensor.soc", "100", "%"),
        ("sensor.soc", "-1", "%"),
        ("sensor.vehicle_time", (NOW - timedelta(seconds=901)).isoformat()),
        ("sensor.vehicle_time", (NOW + timedelta(seconds=1)).isoformat()),
    ],
)
def test_start_rechecks_each_condition_at_dispatch(site, change):
    site.update(event(*change))
    assert site.start_blocker(NOW, PLAN)


@pytest.mark.parametrize("key", sorted(make_site().watched))
def test_reject_missing_or_unknown_reports_instead_of_last_good(site, key):
    site.update({"entity_id": key})
    assert site.start_blocker(NOW, PLAN)


@pytest.mark.parametrize(
    "reading",
    [
        ("sensor.ev_charger_lab_status", "available"),
        (ids.GOODWE_HOUSE_CONSUMPTION, "2200", "W"),
        (ids.GOODWE_PV_POWER, "0", "W"),
    ],
)
def test_different_sources_require_individual_fresh_reports(site, reading):
    site.update(event(*reading, at=NOW - timedelta(seconds=121)))
    assert site.start_blocker(NOW, PLAN)


@pytest.mark.parametrize("entity", [POWER, SWITCH, PLUG])
@pytest.mark.parametrize(
    "bad_time",
    [
        None,
        "bad",
        (NOW - timedelta(seconds=121)).isoformat(),
        (NOW + timedelta(seconds=1)).isoformat(),
    ],
)
def test_feedback_rejects_bad_report_times_even_when_updated_now(
    site, entity, bad_time
):
    fresh = event(
        entity,
        {POWER: "0", SWITCH: "off", PLUG: "connected"}[entity],
        "W" if entity == POWER else None,
    )
    site.update(fresh | {"last_reported": bad_time})
    assert site.feedback(NOW) is None
    assert site.start_blocker(NOW, PLAN)


@pytest.mark.parametrize(
    "power,unit",
    [
        ("0", None),
        ("0", "kWh"),
        ("-1", "W"),
        ("inf", "W"),
        ("NaN", "kW"),
        ("unknown", "kW"),
        (False, "W"),
    ],
)
def test_feedback_rejects_bad_power(site, power, unit):
    site.update(event(POWER, power, unit))
    assert site.feedback(NOW) is None


@pytest.mark.parametrize("power,unit", [("6600", "W"), ("6.6", "kW")])
def test_running_accounts_for_charger_in_house_and_original_power_report(
    site, power, unit
):
    original = NOW - timedelta(seconds=30)
    site.update(event(POWER, power, unit, at=original))
    site.update(event(SWITCH, "on"))
    site.update(event("sensor.ev_charger_lab_status", "charging"))
    site.update(event(ids.GOODWE_HOUSE_CONSUMPTION, "9100", "W"))
    assert site.feedback(NOW) == Feedback(original, True, True, 6600)
    assert site.start_blocker(NOW, PLAN)
    assert site.running_blocker(NOW, PLAN) is None
    site.update(event(ids.GOODWE_HOUSE_CONSUMPTION, "9650", "W"))
    assert site.running_blocker(NOW, PLAN)
    site.update(event(ids.GOODWE_HOUSE_CONSUMPTION, "9100", "W"))
    site.update(event("input_boolean.fast_export", "on"))
    assert site.running_blocker(NOW, PLAN)
    site.update(event(PLUG, "disconnected"))
    assert site.feedback(NOW) == Feedback(original, False, True, 6600)


@pytest.mark.parametrize(
    "plan",
    [
        {},
        PLAN | {"reserve_kwh": float("nan")},
        PLAN | {"morning_required_kwh": None},
        PLAN | {"morning_required_kwh": float("nan")},
        PLAN | {"morning_required_kwh": -1},
        {k: v for k, v in PLAN.items() if k != "morning_required_kwh"},
        PLAN | {"ev_target_percent": True},
        PLAN | {"assumptions": PLAN["assumptions"] | {"charger_kw": 6.9}},
    ],
)
def test_refuse_unusable_or_mismatched_plan(site, plan):
    assert site.start_blocker(NOW, plan)


def test_goodwe_runtime_receipt_must_be_current(site):
    site.update(
        event(ids.GOODWE_TIMESTAMP, NOW.isoformat())
        | {"last_updated": (NOW - timedelta(seconds=121)).isoformat()}
    )
    assert site.start_blocker(NOW, PLAN)


def test_privacy_only_home_boolean_is_retained(site):
    site.update(
        event("device_tracker.vehicle", "private-zone")
        | {"attributes": {"extra": "private-detail"}}
    )
    site.update(event("sensor.unrelated", "private-state"))
    assert "private" not in repr(vars(site))
    assert site.start_blocker(NOW, PLAN)
