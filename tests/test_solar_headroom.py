from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from energy_optimizer.solar_export import ForecastSlot
from energy_optimizer.solar_headroom import HeadroomConfig, Vehicle, plan_solar_headroom

START = datetime(2026, 12, 11, 19, tzinfo=UTC)  # 05:00 Brisbane
STEP = timedelta(minutes=5)
CONFIG = HeadroomConfig(
    maximum_charge_kw=10,
    maximum_discharge_kw=10,
    maximum_export_kw=5,
    charger_kw=6,
    charge_efficiency=1,
    discharge_efficiency=1,
)
WORK = Vehicle(
    plugged_in=True,
    fresh=True,
    at_home=True,
    charging=False,
    required_ac_kwh=6,
    ready_by_utc=START + timedelta(hours=1),
)


def day():
    return [
        ForecastSlot(
            START + i * STEP,
            START + (i + 1) * STEP,
            0 if i < 24 else 9,
            1,
            0.4,
            0.45 if i < 24 else -0.05,
        )
        for i in range(120)
    ]


def plan(**changes):
    inputs = dict(
        created_at_utc=START,
        initial_energy_kwh=26,
        reserve_kwh=12,
        slots=day(),
        solar_p50_kw=[0] * 24 + [10] * 96,
        morning_end_utc=START + timedelta(hours=3),
        recharge_deadline_utc=START + timedelta(hours=10),
        vehicle=WORK,
        config=CONFIG,
        calibrated=True,
    )
    return plan_solar_headroom(**(inputs | changes))


def test_ev_only_preserves_the_energy_plan_without_inventing_export_economics():
    unknown = replace(CONFIG, maximum_export_kw=0)
    assert "power_limits_unknown" in plan(config=unknown)["blockers"]
    result = plan(config=replace(unknown, ev_only=True))
    reference = plan()
    assert result["action"] == "CHARGE_EV"
    assert result["next_ev_ac_kwh"] == 0.5
    assert result["next_export_kwh"] == 0
    for key in ("windows", "minimum_energy_kwh", "recharged_at_utc"):
        assert result[key] == reference[key]
    assert result["baseline_excess_kwh"] == pytest.approx(
        reference["baseline_excess_kwh"]
    )
    assert "export_limit_unknown" in result["reasons"]
    assert "curtailment_expected" not in result["reasons"]
    assert "negative_feed_in" not in result["reasons"]
    for key in (
        "baseline_curtailment_kwh",
        "negative_feed_in_kwh",
        "avoided_curtailment_kwh",
        "net_model_value_aud",
        "p10_model_value_aud",
    ):
        assert result[key] is None


@pytest.mark.parametrize("limit", [0, 5])
def test_ev_only_always_holds_when_disconnected(limit):
    result = plan(
        config=replace(CONFIG, ev_only=True, maximum_export_kw=limit),
        vehicle=Vehicle(False, True, False, False),
    )
    assert result["action"] == "HOLD"
    assert "ev_only_export_disabled" in result["blockers"]
    assert result["next_export_kwh"] == result["battery_export_kwh"] == 0
    assert not result["windows"]


def test_strong_daily_forecast_releases_energy_but_keeps_morning_cover():
    at_threshold = plan(daily_solar_kwh=80, reserve_kwh=8, initial_energy_kwh=9)
    assert at_threshold["reserve_kwh"] == 4
    assert at_threshold["morning_required_kwh"] == pytest.approx(6)
    assert at_threshold["ev_ac_kwh"] == pytest.approx(3)
    assert at_threshold["minimum_energy_kwh"] == pytest.approx(4)
    assert at_threshold["extra_grid_import_kwh"] == 0
    assert at_threshold["reserve_stage"] == "high_solar"
    below = plan(daily_solar_kwh=79.999, reserve_kwh=8, initial_energy_kwh=9)
    assert below["reserve_kwh"] == 8 and below["action"] == "HOLD"


def recent_surplus(boundary):
    return [
        dict(
            slot_utc=boundary - i * STEP,
            observed_at_utc=boundary - i * STEP + timedelta(seconds=6),
            pv_power_w=1200,
            house_consumption_w=1000,
            telemetry_is_healthy=True,
        )
        for i in range(6, 0, -1)
    ]


def test_six_completed_surplus_samples_unlock_five_percent_for_unplugged_sales():
    # The fifth sample alone is insufficient. All six slots precede the open slot.
    boundary = START + 6 * STEP
    recent = recent_surplus(boundary)
    inputs = dict(
        created_at_utc=boundary,
        slots=day()[6:],
        solar_p50_kw=[0] * 18 + [10] * 96,
        initial_energy_kwh=5,
        reserve_kwh=8,
        daily_solar_kwh=85,
        current_observation=dict(
            recent[-1], slot_utc=boundary, observed_at_utc=boundary
        ),
        vehicle=Vehicle(False, True, False, False),
    )
    result = plan(recent_observations=recent, **inputs)
    assert result["reserve_stage"] == "measured_surplus"
    assert result["reserve_kwh"] == 2
    assert result["action"] == "EXPORT_BATTERY"
    assert result["minimum_energy_kwh"] >= 2
    assert result["extra_grid_import_kwh"] == 0
    assert plan(recent_observations=recent[1:], **inputs)["reserve_kwh"] == 4


def marginal_refill():
    # From 07:00 to 16:00 P10 nets 1.75 kW. After two hours of house
    # demand that leaves 39.75 kWh without charging. P50 nets 5.75 kW.
    slots = day() + [
        replace(day()[-1], start_utc=START + i * STEP, end_utc=START + (i + 1) * STEP)
        for i in range(120, 132)
    ]
    return dict(
        slots=[
            replace(q, solar_p10_kw=2.75) if i >= 24 else q for i, q in enumerate(slots)
        ],
        solar_p50_kw=[0] * 24 + [6.75] * 108,
        morning_end_utc=START + timedelta(hours=4),
        recharge_deadline_utc=START + timedelta(hours=11),
    )


def test_rejected_ev_morning_can_refill_with_limited_credit_after_nine():
    inputs = marginal_refill()
    result = plan(
        **inputs,
        config=replace(CONFIG, minimum_session_minutes=15, refill_p50_weight=0.15),
    )
    assert result["action"] == "CHARGE_EV"
    # Only the last seven hours receive 0.60 kW extra. At 15:30 there is
    # room for one 1.5 kWh block, even though two could refill by 16:00.
    assert result["ev_ac_kwh"] == 1.5
    assert result["refill_basis"] == "adjusted_solar"
    assert result["recharged_at_utc"] == "2026-12-12T05:00:00+00:00"
    assert result["p10_terminal_energy_kwh"] == pytest.approx(38.25)
    assert result["extra_grid_import_kwh"] == 0
    assert result["solar_takeover_utc"] == (START + STEP * 24).isoformat()
    strict = plan(**inputs, config=replace(CONFIG, refill_p50_weight=0))
    assert strict["action"] == "HOLD"
    assert "recharge_target_missed" in strict["blockers"]


def test_late_cloud_cannot_hide_new_grid_dependence_on_the_low_solar_path():
    inputs = marginal_refill()
    for i in range(24, 132):
        q = inputs["slots"][i]
        if i < 48:
            inputs["slots"][i] = replace(q, solar_p10_kw=2)
        elif i < 60:
            # A 4 kW deficit from 9 to 10 am takes the baseline to the
            # reserve. The blended forecast would just cover a 1.5 kWh EV draw.
            inputs["slots"][i] = replace(q, solar_p10_kw=0, household_kw=4)
        else:
            inputs["slots"][i] = replace(q, solar_p10_kw=5.5)
        inputs["solar_p50_kw"][i] = 10
    result = plan(**inputs, initial_energy_kwh=16)
    assert result["action"] == "HOLD"
    assert "insufficient_power_or_reserve" in result["blockers"]
    assert not result["windows"]


def test_departing_ev_can_extend_a_partial_charge_but_sale_must_cover_wear():
    inputs = marginal_refill()
    partial = plan(
        **inputs, initial_energy_kwh=28, config=replace(CONFIG, refill_p50_weight=0)
    )
    assert partial["ev_ac_kwh"] == pytest.approx(1.5)
    assert partial["refill_basis"] == "p10"
    assert "adjusted_refill_cutoff_utc" not in partial
    extended = plan(**inputs, initial_energy_kwh=28)
    assert extended["assumptions"]["refill_p50_weight"] == 0.9
    assert extended["ev_ac_kwh"] == pytest.approx(6)
    assert extended["refill_basis"] == "adjusted_solar"
    assert extended["extra_grid_import_kwh"] == 0
    assert extended["recharged_at_utc"] <= extended["adjusted_refill_cutoff_utc"]
    assert extended["p10_terminal_shortfall_kwh"] == pytest.approx(4.25)
    sale = plan(**inputs, vehicle=Vehicle(False, True, False, False))
    assert sale["action"] == "HOLD"
    assert "export_margin_insufficient" in sale["blockers"]


def test_paid_sale_can_use_expected_refill_after_nine_and_keeps_p10_risk_cost():
    inputs = marginal_refill()
    inputs["vehicle"] = Vehicle(False, True, False, False)
    inputs["slots"] = [
        replace(q, export_aud_per_kwh=1.25 if i < 4 else -0.05)
        for i, q in enumerate(inputs["slots"])
    ]
    prior = plan(**inputs, config=replace(CONFIG, refill_p50_weight=0))
    assert prior["action"] == "HOLD"
    assert "recharge_target_missed" in prior["blockers"]
    sale = plan(**inputs)
    assert sale["action"] == "EXPORT_BATTERY"
    assert sale["refill_basis"] == "adjusted_solar"
    assert sale["assumptions"]["refill_p50_weight"] == 0.9
    assert sale["recharged_at_utc"] <= sale["adjusted_refill_cutoff_utc"]
    assert sale["next_export_kwh"] == pytest.approx(5 / 12)
    assert sale["battery_export_kwh"] == pytest.approx(5 / 3)
    assert sale["p10_terminal_shortfall_kwh"] == pytest.approx(5 / 3)
    assert sale["battery_wear_aud"] == pytest.approx(0.08 * 5 / 3)
    assert sale["p10_model_value_aud"] == pytest.approx((1.25 - 0.08 - 0.4) * 5 / 3)
    assert sale["extra_grid_import_kwh"] == sale["next_ev_ac_kwh"] == 0
    assert sale["no_command_issued"] and not sale["execution_ready"]


@pytest.mark.parametrize("price", [0, -0.05])
def test_adjusted_sale_waits_for_a_positive_interval_and_includes_losses(price):
    inputs = marginal_refill()
    inputs["vehicle"] = Vehicle(False, True, False, False)
    inputs["slots"] = [
        replace(q, export_aud_per_kwh=1.25 if 1 <= i <= 4 else price)
        for i, q in enumerate(inputs["slots"])
    ]
    result = plan(**inputs, config=replace(CONFIG, discharge_efficiency=0.9))
    assert result["action"] == "EXPORT_BATTERY"
    assert result["refill_basis"] == "adjusted_solar"
    assert result["next_export_kwh"] == 0
    assert result["windows"][0]["start_utc"] == (START + STEP).isoformat()
    assert result["battery_wear_aud"] == pytest.approx(
        result["battery_export_kwh"] / 0.9 * 0.08
    )


def test_expected_solar_can_support_extra_blocks_only_after_nine():
    inputs = marginal_refill()
    inputs["solar_p50_kw"] = [0] * 24 + [3.75] * 108
    half = plan(**inputs, config=replace(CONFIG, refill_p50_weight=0.5))
    expected = plan(**inputs, config=replace(CONFIG, refill_p50_weight=1))
    # P10 leaves 38.875 kWh at 15:30. The 6.5 hours from 09:00 add
    # 3.25 or 6.5 kWh. Only complete 0.5 kWh blocks fit.
    assert half["ev_ac_kwh"] == 2
    assert expected["ev_ac_kwh"] == 5
    assert expected["recharged_at_utc"] <= expected["adjusted_refill_cutoff_utc"]
    assert expected["morning_required_kwh"] == half["morning_required_kwh"]
    assert expected["extra_grid_import_kwh"] == 0
    assert expected["p10_terminal_energy_kwh"] == pytest.approx(34.75)


@pytest.mark.parametrize("bad_weight", [True, -0.01, 1.01, float("nan")])
def test_invalid_refill_settings_block_the_replay(bad_weight):
    from energy_optimizer.solar_headroom_replay import replay_headroom

    result = replay_headroom(recorded(), charger_kw=6, refill_p50_weight=bad_weight)
    assert result["action"] == "HOLD"
    assert result["no_command_issued"]


def test_work_departure_creates_headroom_then_recovers_without_imports():
    result = plan()
    assert result["action"] == "CHARGE_EV"
    assert result["ev_ac_kwh"] == pytest.approx(6)
    assert result["battery_export_kwh"] == 0
    assert result["minimum_energy_kwh"] == pytest.approx(18)
    assert result["recharged_at_utc"] == "2026-12-11T23:45:00+00:00"
    assert result["extra_grid_import_kwh"] == 0
    assert result["windows"][-1]["end_utc"] == WORK.ready_by_utc.isoformat()
    assert result["no_command_issued"] and not result["execution_ready"]


@pytest.mark.parametrize(
    "vehicle,changes,reason",
    [
        (replace(WORK, plugged_in=None), {}, "plug_state_unverified"),
        (replace(WORK, plugged_in=False, fresh=False), {}, "plug_state_unverified"),
        (replace(WORK, charging=True), {}, "charging_or_idle_unknown"),
        (replace(WORK, at_home=None), {}, "home_unverified"),
        (replace(WORK, required_ac_kwh=None), {}, "ev_need_unverified"),
        (WORK, {"config": replace(CONFIG, charger_kw=0)}, "charger_limit_unknown"),
        (WORK, {"reserve_kwh": 26}, "no_headroom_above_reserve"),
        (WORK, {"calibrated": False}, "calibration_evidence_insufficient"),
        (WORK, {"slots": day()[1:]}, "forecast_coverage_invalid"),
        (WORK, {"solar_p50_kw": [0] * 120}, "solar_bands_invalid"),
    ],
)
def test_unverified_input_never_assumes_export_or_charging(vehicle, changes, reason):
    result = plan(vehicle=vehicle, **changes)
    assert result["action"] == "HOLD" and reason in result["blockers"]
    assert not result["windows"]


def test_half_kwh_available_above_house_cover_is_enough_for_one_five_minute_top_up():
    result = plan(initial_energy_kwh=14.55)
    assert result["ev_ac_kwh"] == pytest.approx(0.5)
    assert result["ev_shortfall_ac_kwh"] == pytest.approx(5.5)
    assert result["minimum_energy_kwh"] == pytest.approx(12.05)
    assert result["windows"][0]["end_utc"] == (START + STEP).isoformat()
    assert plan(initial_energy_kwh=14.49)["action"] == "HOLD"
    assert plan(vehicle=replace(WORK, required_ac_kwh=0.49))["action"] == "HOLD"


def test_partial_departure_reports_shortfall_and_reason_for_stopping():
    result = plan(vehicle=replace(WORK, required_ac_kwh=10), initial_energy_kwh=18)
    assert result["ev_ac_kwh"] == pytest.approx(4)
    assert result["minimum_energy_kwh"] == pytest.approx(12)
    assert result["ev_shortfall_ac_kwh"] == pytest.approx(6)
    assert "insufficient_power_or_reserve" in result["rejected_windows"]
    assert result["windows"] == [
        dict(
            start_utc=START.isoformat(),
            end_utc=(START + 8 * STEP).isoformat(),
            ac_kwh=4,
        )
    ]


def test_export_must_still_pay_if_weaker_solar_displaces_valuable_later_sales():
    slots = day()
    for i in range(24, 84):
        slots[i] = replace(slots[i], solar_p10_kw=3)
    for i in range(84, 120):
        slots[i] = replace(slots[i], export_aud_per_kwh=0.7)
    result = plan(vehicle=Vehicle(False, True, False, False), slots=slots)
    assert result["action"] == "HOLD"
    assert "export_margin_insufficient" in result["blockers"]


def test_replay_can_compare_the_same_ev_day_with_and_without_the_adjustment():
    from energy_optimizer.solar_headroom_replay import headroom_report

    value = recorded()
    solar = value["observation"]["solcast_today_kwh_json"]["intervals"]
    for interval in solar[4:22]:
        interval.update(estimate10_kw=3.1, estimate_kw=9.5)
    strict = headroom_report([value], charger_kw=6, refill_p50_weight=0)
    assert strict["results"][0]["blockers"] == ["recharge_target_missed"]
    adjusted = headroom_report([value], charger_kw=6)["results"][0]
    assert adjusted["action"] == "CHARGE_EV"
    assert adjusted["refill_basis"] == "adjusted_solar"
    assert adjusted["refill_adjustment_start_utc"] == "2026-12-11T23:00:00+00:00"
    assert adjusted["adjusted_refill_cutoff_utc"] == "2026-12-12T05:30:00+00:00"
    assert adjusted["recharged_at_utc"] <= adjusted["adjusted_refill_cutoff_utc"]
    assert adjusted["p10_terminal_shortfall_kwh"] > 0
    assert adjusted["no_command_issued"] and not adjusted["execution_ready"]
    assert solar[4]["estimate10_kw"] == 3.1


def test_headroom_replay_discloses_exact_amber_offset_and_rejects_any_real_gap():
    value = recorded()
    price = value["observation"]["amber_export_forecast_json"][3]
    raw_start = price["start_time"] + timedelta(seconds=1)
    price.update(start_time=raw_start, duration=5)
    result = replay(value)
    assert result["action"] == "CHARGE_EV"
    assert result["provenance"]["amber_start_offsets_interpreted"] == 1
    assert price["start_time"] == raw_start
    price["start_time"] += timedelta(seconds=1)
    assert replay(value)["action"] == "HOLD"


def test_report_both_routes_and_blocked_morning_in_one_local_bundle():
    from energy_optimizer.solar_headroom_replay import headroom_report

    unplugged = recorded()
    unplugged["observation"].update(
        ev_plugged_in=False, ev_energy_required_kwh=None, ev_ready_by_local=None
    )
    unplugged["reserve"]["ev_demand_kwh"] = 0
    report = headroom_report([recorded(), unplugged, {}], charger_kw=6)
    assert report["action_counts"] == {"CHARGE_EV": 1, "EXPORT_BATTERY": 1, "HOLD": 1}
    assert report["no_command_issued"] and report["database_write_performed"] is False
    assert report["results"][1]["ev_ac_kwh"] == 0
    with pytest.raises(ValueError):
        headroom_report([{}] * 201)


@pytest.mark.parametrize(
    "section,key,bad",
    [
        ("observation", "ev_telemetry_updated_at_utc", START + STEP),
        ("observation", "ev_telemetry_updated_at_utc", START - 4 * STEP),
        ("observation", "ev_vehicle_online", False),
        ("observation", "ev_power_w", 2000),
        ("observation", "battery_soc_percent", 101),
        ("observation", "sign_convention_status", "unconfirmed"),
        ("observation", "ev_plugged_in", None),
        ("observation", "solcast_today_kwh_json", {"estimate_kwh": 100}),
        ("observation", "amber_export_forecast_json", []),
        ("observation", "ev_ready_by_local", "invalid"),
        ("reserve", "forecast_run_id", 99),
        ("reserve", "observation_timestamp_utc", START - STEP),
        ("reserve", "ev_demand_kwh", 12),
        ("reserve", "capacity_capped_reserve_kwh", 40),
        (
            "decision",
            "assumption_snapshot_json",
            {
                "items": [
                    {"name": "maximum_grid_charge_power", "value": 5000},
                    {"name": "charge_efficiency", "value": 0},
                ]
            },
        ),
        ("forecast", "created_at_utc", START + STEP),
        ("forecast", "created_at_utc", START - timedelta(days=1)),
        ("forecast", "id", 7),
    ],
)
def test_inconsistent_or_missing_evidence_blocks_replay(section, key, bad):
    value = recorded()
    value[section][key] = bad
    result = replay(value)
    assert result["action"] == "HOLD" and result["blockers"]
    assert result["no_command_issued"] and not result["windows"]


def recorded():
    identity = dict(
        forecast_type="baseline_household_load",
        model_version="v1",
        alignment_version="full_5m_v1",
        training_policy="verified_preferred",
    )
    calibration = dict(
        identity=identity,
        identity_matches=True,
        status="good",
        independent_evidence_sufficient=True,
        required_horizons_present=True,
        rollup_backfill_complete=True,
    )
    points = day() + [
        ForecastSlot(START + i * STEP, START + (i + 1) * STEP, 2, 1, 0.4, 0.05)
        for i in range(120, 150)
    ]
    return dict(
        decision=dict(
            id=42,
            input_hash="fixture",
            created_at_utc=START,
            forecast_run_id=2,
            reserve_run_id=3,
            input_snapshot_json=dict(
                calibration=calibration, observation_collected_at_utc=START
            ),
            constraint_snapshot_json=dict(
                maximum_discharge_power_w=10000, maximum_export_power_w=5000
            ),
            assumption_snapshot_json=dict(
                items=[
                    dict(name="maximum_grid_charge_power", value=10000),
                    dict(name="charge_efficiency", value=0.95),
                    dict(name="discharge_efficiency", value=0.95),
                ]
            ),
        ),
        observation=dict(
            observed_at_utc=START,
            slot_utc=START,
            telemetry_is_healthy=True,
            house_consumption_w=1000,
            pv_power_w=0,
            battery_soc_percent=65,
            sign_convention_status="confirmed",
            health_domains_json={
                k: dict(is_healthy=True) for k in ("telemetry", "price", "solar")
            },
            ev_telemetry_fresh=True,
            ev_vehicle_online=True,
            ev_telemetry_updated_at_utc=START,
            ev_plugged_in=True,
            ev_at_home=True,
            ev_charging_active=False,
            ev_energy_required_kwh=6,
            ev_ready_by_local=WORK.ready_by_utc,
            solcast_today_kwh_json=dict(
                intervals=[
                    dict(
                        period_start_utc=s.start_utc,
                        period_end_utc=s.start_utc + 6 * STEP,
                        estimate10_kw=s.solar_p10_kw,
                        estimate_kw=s.solar_p10_kw + 0.5,
                    )
                    for s in points[::6]
                ]
            ),
            amber_import_forecast_json=[
                dict(
                    start_time=s.start_utc,
                    end_time=s.end_utc,
                    per_kwh=s.import_aud_per_kwh,
                )
                for s in points
            ],
            amber_export_forecast_json=[
                dict(
                    start_time=s.start_utc,
                    end_time=s.end_utc,
                    per_kwh=s.export_aud_per_kwh,
                )
                for s in points
            ],
        ),
        forecast=dict(
            id=2,
            created_at_utc=START,
            forecast_type=identity["forecast_type"],
            model_version="v1",
            metadata_json=identity,
            points=[
                dict(
                    period_start_utc=s.start_utc,
                    period_end_utc=s.end_utc,
                    unit="W",
                    expected_value=1000,
                )
                for s in points
            ],
        ),
        reserve=dict(
            id=3,
            forecast_run_id=2,
            evaluation_timestamp_utc=START,
            observation_timestamp_utc=START,
            observation_is_stale=False,
            usable_battery_capacity_kwh=40,
            battery_energy_kwh=26,
            technical_reserve_kwh=8,
            emergency_reserve_kwh=6,
            recommended_reserve_kwh=14,
            ev_demand_kwh=6,
        ),
    )


def replay(value):
    from energy_optimizer.solar_headroom_replay import replay_headroom

    return replay_headroom(value, charger_kw=6)


def test_full_p50_credit_stops_at_buffer_and_cannot_unlock_an_unprofitable_sale():
    from energy_optimizer.solar_headroom_replay import replay_headroom

    value = recorded()
    observation = value["observation"]
    for interval in observation["solcast_today_kwh_json"]["intervals"][4:22]:
        interval.update(estimate10_kw=2.5, estimate_kw=4.1)
    prior = replay_headroom(value, charger_kw=6, refill_p50_weight=0.5)
    assert prior["blockers"] == ["recharge_target_missed"]
    default = replay(value)
    assert default["policy_version"] == "solar-headroom-v8"
    assert default["ev_ac_kwh"] == pytest.approx(2.5)
    assert default["next_ev_ac_kwh"] == 0.5
    assert default["recharged_at_utc"] <= default["adjusted_refill_cutoff_utc"]
    full = replay_headroom(value, charger_kw=6, refill_p50_weight=1)
    assert full["refill_basis"] == "adjusted_solar"
    assert full["ev_ac_kwh"] == pytest.approx(3.5)
    assert full["next_ev_ac_kwh"] == 0.5
    assert full["recharged_at_utc"] == "2026-12-12T05:30:00+00:00"
    assert full["reserve_kwh"] == prior["reserve_kwh"]
    assert full["p10_terminal_shortfall_kwh"] > 0
    observation.update(
        ev_plugged_in=False, ev_energy_required_kwh=None, ev_ready_by_local=None
    )
    value["reserve"]["ev_demand_kwh"] = 0
    sale = replay_headroom(value, charger_kw=6, refill_p50_weight=1)
    assert sale["action"] == "HOLD"
    assert sale["refill_basis"] == "p10"
    assert sale["next_export_kwh"] == 0


def test_replay_rechecks_paid_sales_and_reports_their_cost_after_wear():
    from energy_optimizer.solar_headroom_replay import replay_headroom

    value = recorded()
    observation = value["observation"]
    observation.update(
        ev_plugged_in=False, ev_energy_required_kwh=None, ev_ready_by_local=None
    )
    value["reserve"]["ev_demand_kwh"] = 0
    for interval in observation["solcast_today_kwh_json"]["intervals"][4:22]:
        interval.update(estimate10_kw=2.5, estimate_kw=4.1)
    for interval in observation["amber_export_forecast_json"][:4]:
        interval.update(per_kwh=1.25)
    strict = replay_headroom(value, charger_kw=6, refill_p50_weight=0)
    assert strict["action"] == "HOLD"
    result = replay(value)
    assert result["action"] == "EXPORT_BATTERY"
    assert result["refill_basis"] == "adjusted_solar"
    assert result["next_export_kwh"] > 0
    assert result["battery_wear_aud"] > 0
    assert (
        min(
            result[k]
            for k in (
                "net_model_value_aud",
                "p10_model_value_aud",
                "adjusted_model_value_aud",
            )
        )
        >= 0.25
    )


@pytest.mark.parametrize("plugged", [True, False])
def test_headroom_rejects_recharge_after_4pm_brisbane(plugged):
    value = recorded()
    observation = value["observation"]
    if not plugged:
        observation.update(
            ev_plugged_in=False, ev_energy_required_kwh=None, ev_ready_by_local=None
        )
        value["reserve"]["ev_demand_kwh"] = 0
    # Even the adjusted path cannot refill before 16:00. Later solar is excluded.
    intervals = observation["solcast_today_kwh_json"]["intervals"]
    for interval in intervals[4:22]:  # 07:00–16:00 Brisbane
        interval.update(estimate10_kw=2.5, estimate_kw=3.3)
    for interval in intervals[22:]:
        interval.update(estimate10_kw=6, estimate_kw=7)
    result = replay(value)
    assert result["action"] == "HOLD"
    assert "recharge_target_missed" in result["blockers"]
    assert result["recharge_deadline_utc"] == "2026-12-12T06:00:00+00:00"


def test_brief_sun_before_takeover_does_not_release_the_household_reserve():
    slots = day()
    slots[6] = replace(slots[6], solar_p10_kw=4)
    p50 = [0] * 24 + [10] * 96
    p50[6] = 4
    result = plan(slots=slots, solar_p50_kw=p50, initial_energy_kwh=15.2)
    assert result["solar_takeover_utc"] == (START + 24 * STEP).isoformat()
    # 23 deficit intervals minus one short 3 kW surplus.
    assert result["morning_required_kwh"] == pytest.approx(13 + 2 / 3)
    assert result["ev_ac_kwh"] == pytest.approx(1.5)
    assert result["minimum_energy_kwh"] >= 12


def test_battery_sale_keeps_dynamic_household_cover_despite_later_cloud():
    slots = day()
    for i in range(30, 42):
        slots[i] = replace(slots[i], solar_p10_kw=0, household_kw=6)
    result = plan(
        slots=slots, initial_energy_kwh=18, vehicle=Vehicle(False, True, False, False)
    )
    assert result["action"] == "EXPORT_BATTERY"
    assert result["morning_required_kwh"] == pytest.approx(14)
    # Starts at 18, spends 2, recovers 4, spends 6, must retain 12.
    assert 0 < result["battery_export_kwh"] <= 2
    assert result["extra_grid_import_kwh"] == 0


def test_no_sale_against_an_outstanding_ev_request_without_a_connected_vehicle():
    value = recorded()
    value["observation"]["ev_plugged_in"] = False
    result = replay(value)
    assert result["action"] == "HOLD"
    assert "unallocated_ev_demand" in result["blockers"]


def strong_morning():
    value = recorded()
    now = START + 6 * STEP
    value["decision"]["created_at_utc"] = now
    value["decision"]["input_snapshot_json"]["observation_collected_at_utc"] = now
    value["forecast"]["created_at_utc"] = now
    value["reserve"].update(evaluation_timestamp_utc=now, observation_timestamp_utc=now)
    value["observation"].update(
        slot_utc=now,
        observed_at_utc=now,
        ev_telemetry_updated_at_utc=now,
        telemetry_is_healthy=True,
        pv_power_w=1600,
        house_consumption_w=1200,
    )
    value["observation"]["solcast_today_kwh_json"]["estimate_kwh"] = 80
    value["recent_observations"] = recent_surplus(now)
    return value


def test_replay_explains_staged_floor_without_changing_the_linked_reserve():
    value = strong_morning()
    result = replay(value)
    assert result["reserve_kwh"] == 2
    assert result["reserve_percent"] == 5
    assert result["daily_solar_kwh"] == 80
    assert result["linked_reserve_kwh"] == 14
    assert result["action"] == "CHARGE_EV"
    assert result["no_command_issued"] and not result["execution_ready"]
    assert value["reserve"]["technical_reserve_kwh"] == 8
    assert value["reserve"]["emergency_reserve_kwh"] == 6
    del value["recent_observations"]
    assert replay(value)["reserve_percent"] == 10


@pytest.mark.parametrize(
    "change",
    [
        {"pv_power_w": 1000},
        {"pv_power_w": float("inf")},
        {"house_consumption_w": None},
        {"house_consumption_w": -1},
        {"telemetry_is_healthy": False},
        {"reprocessed_at_utc": START + 10 * STEP},
        {"observed_at_utc": START + 6 * STEP},
        {"slot_utc": START + STEP},
        {"slot_utc": START.replace(tzinfo=None)},
    ],
)
def test_unproven_measured_surplus_never_spends_the_last_five_percent(change):
    value = strong_morning()
    value["recent_observations"][0].update(change)
    assert replay(value)["reserve_percent"] == 10


@pytest.mark.parametrize("pv", [1100, 1200])
def test_latest_site_reading_can_veto_but_never_replace_six_completed_slots(pv):
    value = strong_morning()
    value["observation"]["pv_power_w"] = pv
    assert replay(value)["reserve_percent"] == 10


def test_pre_five_readings_cannot_lower_the_high_solar_floor():
    value = recorded()
    value["observation"]["solcast_today_kwh_json"]["estimate_kwh"] = 85
    value["recent_observations"] = recent_surplus(START)
    assert replay(value)["reserve_percent"] == 10


def test_replay_explains_why_high_solar_floor_reverts_in_the_next_snapshot():
    value = strong_morning()
    value["observation"]["solcast_today_kwh_json"]["estimate_kwh"] = 79.9
    result = replay(value)
    assert result["reserve_percent"] == 20
    assert result["reserve_stage"] == "ordinary"
    assert "strong_solar" not in result["reasons"]
    del value["observation"]["solcast_today_kwh_json"]["estimate_kwh"]
    result = replay(value)
    assert result["reserve_percent"] == 20
    assert result["reserve_stage"] == "daily_estimate_unavailable"


def test_full_day_reserve_does_not_block_a_morning_refill_scenario():
    value = recorded()
    value["reserve"].update(recommended_reserve_kwh=40, capacity_capped_reserve_kwh=40)
    result = replay(value)
    assert result["action"] == "CHARGE_EV"
    assert result["linked_reserve_kwh"] == 40
    assert result["reserve_kwh"] == 8
    # 2 hours at 1.2 kW minus 0 kW P10 before 07:00, adjusted for discharge.
    assert result["solar_takeover_utc"] == "2026-12-11T21:00:00+00:00"
    assert result["morning_required_kwh"] == pytest.approx(10.526316)
    assert result["ev_ac_kwh"] == 6
    assert value["reserve"]["recommended_reserve_kwh"] == 40


def test_only_next_complete_five_minutes_are_released_even_with_a_full_plan():
    result = replay(recorded())
    assert result["ev_ac_kwh"] == 6
    assert result["next_ev_ac_kwh"] == pytest.approx(0.5)
    assert result["next_review_utc"] == (START + STEP).isoformat()
    assert result["next_interval_start_utc"] == START.isoformat()
    later = plan(vehicle=replace(WORK, ready_by_utc=None))
    assert later["ev_ac_kwh"] > 0
    assert later["next_ev_ac_kwh"] == 0


def reviewed():
    value = recorded()
    slot = START + STEP
    seen = slot + timedelta(seconds=6)
    value["review"] = dict(
        created_at_utc=slot + timedelta(seconds=20),
        observation=dict(
            value["observation"],
            slot_utc=slot,
            observed_at_utc=seen,
            ev_telemetry_updated_at_utc=seen,
            telemetry_is_healthy=True,
            battery_soc_percent=40,
            house_consumption_w=1100,
            pv_power_w=0,
            ev_energy_required_kwh=1.25,
        ),
    )
    return value


def target_day():
    value = recorded()
    value["observation"].update(ev_vehicle_soc_percent=76, ev_energy_required_kwh=None)
    value["reserve"]["ev_demand_kwh"] = 0
    return value


@pytest.mark.parametrize("interim", [False, True])
def test_ev_only_uses_linked_forecasts_before_calibration_matures(interim):
    from energy_optimizer.solar_headroom_replay import replay_headroom

    value = reviewed() if interim else recorded()
    cal = value["decision"]["input_snapshot_json"]["calibration"]
    cal.update(
        status="provisional",
        independent_evidence_sufficient=False,
        required_horizons_present=False,
        quality_blocks=["insufficient_complete_dates"],
    )
    result = replay_headroom(value, charger_kw=6, ev_only=True)
    assert result["action"] == "CHARGE_EV", result["blockers"]
    assert result["provenance"]["calibration"] == cal
    assert result["next_export_kwh"] == 0
    assert result["no_command_issued"] is True
    mixed = replay_headroom(value, charger_kw=6)
    assert mixed["action"] == "HOLD"
    assert "calibration_evidence_insufficient" in mixed["blockers"]


@pytest.mark.parametrize("fault", ["mismatch", "missing", "wrong_model"])
def test_ev_only_still_requires_verified_forecast_identity(fault):
    from energy_optimizer.solar_headroom_replay import replay_headroom

    value = recorded()
    saved = value["decision"]["input_snapshot_json"]
    if fault == "missing":
        saved.pop("calibration")
    elif fault == "wrong_model":
        value["forecast"]["model_version"] = "other"
    else:
        saved["calibration"]["identity_matches"] = False
    result = replay_headroom(value, charger_kw=6, ev_only=True)
    assert result["action"] == "HOLD"
    assert "forecast_identity_unverified" in result["blockers"]


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ([], 0.9),
        (["--ev-only"], 1.0),
        (["--ev-only", "--refill-p50-weight", "0.9"], 0.9),
        (["--ev-only", "--refill-p50-weight", "0"], 0.0),
    ],
)
def test_replay_cli_uses_the_app_weight_schedule_unless_overridden(
    tmp_path, monkeypatch, capsys, extra, expected
):
    import json
    import sys

    from energy_optimizer.timestamps import json_safe
    from tools.replay_solar_headroom import main

    path = tmp_path / "snapshots.json"
    path.write_text(
        json.dumps(json_safe({"snapshots": [target_day()]})), encoding="utf8"
    )
    args = [
        "replay_solar_headroom.py",
        str(path),
        "--charger-kw",
        "7",
        "--ev-target-percent",
        "100",
        "--ev-usable-kwh",
        "80",
        "--ev-weekday-departure",
        "07:00",
        "--ev-weekend-departure",
        "07:00",
    ]
    monkeypatch.setattr(sys, "argv", [*args, *extra])
    assert main() == 0
    plan = json.loads(capsys.readouterr().out)["results"][0]
    assert plan["next_export_kwh"] == 0
    assert plan["assumptions"]["refill_p50_weight"] == expected


@pytest.mark.parametrize(
    ("minutes_early", "weight"), [(60, 0.90), (30, 0.90), (0, 1.0)]
)
@pytest.mark.parametrize("interim", [False, True])
def test_early_ev_reviews_keep_export_and_standard_replays_unchanged(
    monkeypatch, minutes_early, weight, interim
):
    from energy_optimizer.solar_headroom_replay import (
        VehicleChargeTarget,
        headroom_report,
        replay_headroom,
    )

    monkeypatch.setattr(__name__ + ".START", START - timedelta(minutes=minutes_early))
    value = reviewed() if interim else target_day()
    obs = value.get("review", value)["observation"]
    obs.update(ev_vehicle_soc_percent=76, ev_ready_by_local=None)
    target = VehicleChargeTarget(
        target_percent=100,
        usable_kwh=80,
        weekday_departure=time(7),
        weekend_departure=time(7),
    )
    options = dict(charger_kw=7, ev_only=True, vehicle_target=target)
    result = replay_headroom(value, **options)
    assert result["blockers"] == []
    assert result["action"] == "CHARGE_EV"
    assert result["next_export_kwh"] == 0
    assert result["assumptions"]["refill_p50_weight"] == weight
    assert headroom_report([value], **options)["results"][0] == result
    override = replay_headroom(value, **options, refill_p50_weight=0.5)
    assert override["assumptions"]["refill_p50_weight"] == 0.5
    mixed = replay_headroom(value, charger_kw=7, vehicle_target=target)
    if minutes_early:
        assert mixed["blockers"] == ["outside_morning_planning_window"]
        assert replay_headroom(value, charger_kw=7, ev_only=True)["blockers"] == [
            "outside_morning_planning_window"
        ]
    else:
        assert mixed["assumptions"]["refill_p50_weight"] == 0.90
    obs.update(ev_plugged_in=False, ev_energy_required_kwh=None)
    disconnected = replay_headroom(value, **options)
    assert disconnected["action"] == "HOLD"
    assert disconnected["next_export_kwh"] == disconnected["next_ev_ac_kwh"] == 0


def test_ev_only_target_never_uses_an_anchor_issued_before_four(monkeypatch):
    from energy_optimizer.solar_headroom_replay import (
        VehicleChargeTarget,
        replay_headroom,
    )

    monkeypatch.setattr(__name__ + ".START", START - timedelta(minutes=65))
    result = replay_headroom(
        reviewed(),
        charger_kw=7,
        ev_only=True,
        vehicle_target=VehicleChargeTarget(
            target_percent=100,
            usable_kwh=80,
            weekday_departure=time(7),
            weekend_departure=time(7),
        ),
    )
    assert result["blockers"] == ["outside_morning_planning_window"]


def test_vehicle_target_caps_ac_without_changing_linked_reserve_or_observation():
    from energy_optimizer.solar_headroom_replay import (
        VehicleChargeTarget,
        headroom_report,
    )

    value = target_day()
    target = VehicleChargeTarget(target_percent=80, usable_kwh=60)
    result = headroom_report([value], charger_kw=6, vehicle_target=target)["results"][0]
    assert result["action"] == "CHARGE_EV"
    assert result["ev_target_percent"] == 80
    assert result["ev_soc_percent"] == 76
    assert result["ev_target_budget_ac_kwh"] == pytest.approx(2.4)
    assert result["ev_ac_kwh"] == 2.0
    assert "vehicle_soc_target" in result["reasons"]
    assert value["reserve"]["ev_demand_kwh"] == 0
    assert value["observation"]["ev_energy_required_kwh"] is None
    assert replay(value)["action"] == "HOLD"


def test_vehicle_target_schedule_uses_local_day_and_honours_explicit_departure():
    from energy_optimizer.solar_headroom_replay import (
        VehicleChargeTarget,
        replay_headroom,
    )

    target = VehicleChargeTarget.from_settings(
        target_percent=80,
        usable_kwh=60,
        weekday_departure="05:15",
        weekend_departure="05:10",
    )
    value = target_day()
    assert target.weekday_departure == time(5, 15)
    later = replay_headroom(value, charger_kw=6, vehicle_target=target)
    assert later["ev_ac_kwh"] == 1
    assert later["ev_departure_basis"] == "weekend"
    value["observation"]["ev_ready_by_local"] = START + STEP
    explicit = replay_headroom(value, charger_kw=6, vehicle_target=target)
    assert explicit["ev_ac_kwh"] == 0.5
    assert explicit["ev_departure_basis"] == "explicit"
    value["observation"]["ev_ready_by_local"] = None
    scheduled = replay_headroom(value, charger_kw=6, vehicle_target=target)
    assert scheduled["ev_ac_kwh"] == 1
    assert scheduled["ev_departure_basis"] == "weekend"
    assert "scheduled_departure" in scheduled["reasons"]
    solar = replay_headroom(
        value, charger_kw=6, vehicle_target=replace(target, weekend_departure=None)
    )
    assert solar["next_ev_ac_kwh"] == 0
    assert solar["ev_departure_basis"] == "direct_solar_only"
    assert value["observation"]["ev_ready_by_local"] is None


def test_daily_seven_am_cutoff_at_full_vehicle_target():
    from energy_optimizer.solar_headroom_replay import (
        VehicleChargeTarget,
        replay_headroom,
    )

    target = VehicleChargeTarget.from_settings(
        target_percent=100,
        usable_kwh=80,
        weekday_departure="07:00",
        weekend_departure="07:00",
    )
    value = target_day()
    value["observation"].update(
        ev_vehicle_soc_percent=38, ev_ready_by_local=START + 36 * STEP
    )
    result = replay_headroom(value, charger_kw=6.6, ev_only=True, vehicle_target=target)
    assert result["action"] == "CHARGE_EV"
    assert result["ev_target_gap_kwh"] == pytest.approx(49.6)
    assert result["ready_by_utc"] == (START + 24 * STEP).isoformat()
    assert all(w["end_utc"] <= result["ready_by_utc"] for w in result["windows"])
    assert result["next_ev_ac_kwh"] == pytest.approx(0.55)
    value["observation"]["ev_vehicle_soc_percent"] = 100
    full = replay_headroom(value, charger_kw=6.6, ev_only=True, vehicle_target=target)
    assert "vehicle_target_reached" in full["blockers"]
    assert full["next_export_kwh"] == full["next_ev_ac_kwh"] == 0


def test_vehicle_target_review_accounts_for_both_lag_and_open_charging_block():
    from energy_optimizer.solar_headroom_replay import (
        VehicleChargeTarget,
        replay_headroom,
    )

    value = reviewed()
    obs = value["review"]["observation"]
    obs.update(
        ev_vehicle_soc_percent=77.5,
        ev_energy_required_kwh=None,
        ev_telemetry_updated_at_utc=START,
        ev_charging_active=True,
        ev_power_w=6000,
        house_consumption_w=7200,
    )
    target = VehicleChargeTarget(target_percent=80, usable_kwh=60)
    result = replay_headroom(value, charger_kw=6, vehicle_target=target)
    assert result["next_ev_ac_kwh"] == pytest.approx(0.5)
    assert result["ev_target_gap_kwh"] == 1.5
    assert result["ev_telemetry_allowance_kwh"] == pytest.approx(6 * 320 / 3600)
    assert result["ongoing_ac_kwh"] == pytest.approx(6 * 280 / 3600)
    assert result["ev_target_budget_ac_kwh"] == pytest.approx(0.5)
    assert "vehicle_telemetry_lag_allowance" in result["reasons"]
    obs["ev_vehicle_soc_percent"] = 79
    limited = replay_headroom(value, charger_kw=6, vehicle_target=target)
    assert "vehicle_target_budget_exhausted" in limited["blockers"]
    assert limited["action"] == "HOLD"


@pytest.mark.parametrize(
    "bad",
    [
        {"target_percent": 80},
        {"usable_kwh": 60},
        {"weekend_departure": "07:00"},
        {"target_percent": 101, "usable_kwh": 60},
        {"target_percent": False},
        {"target_percent": 80, "usable_kwh": float("inf")},
        {"target_percent": 80, "usable_kwh": 60, "weekday_departure": "7:00"},
        {"target_percent": 80, "usable_kwh": 60, "weekend_departure": "07:00Z"},
        {"target_percent": 80, "usable_kwh": 60, "weekend_departure": "24:00"},
    ],
)
def test_vehicle_target_settings_reject_incomplete_or_invalid_values(bad):
    from energy_optimizer.solar_headroom_replay import VehicleChargeTarget

    assert VehicleChargeTarget.from_settings() is None
    with pytest.raises(ValueError):
        VehicleChargeTarget.from_settings(**bad)


@pytest.mark.parametrize(
    ("changes", "blocker"),
    [
        ({"ev_vehicle_soc_percent": None}, "vehicle_soc_unverified"),
        ({"ev_vehicle_soc_percent": False}, "vehicle_soc_unverified"),
        ({"ev_vehicle_soc_percent": -1}, "vehicle_soc_unverified"),
        ({"ev_vehicle_soc_percent": 101}, "vehicle_soc_unverified"),
        ({"ev_vehicle_soc_percent": 80}, "vehicle_target_reached"),
        ({"ev_vehicle_soc_percent": 89}, "vehicle_target_reached"),
        ({"ev_telemetry_fresh": False}, "vehicle_soc_unverified"),
        ({"ev_vehicle_online": False}, "vehicle_soc_unverified"),
        ({"ev_at_home": None}, "home_unverified"),
        (
            {"ev_telemetry_updated_at_utc": START - STEP * 4},
            "vehicle_timestamp_unverified",
        ),
        ({"ev_charging_active": None}, "charging_or_idle_unknown"),
        ({"ev_energy_required_kwh": 0}, "vehicle_target_budget_exhausted"),
        ({"ev_ready_by_local": "07:00"}, "invalid_snapshot_or_assumptions"),
    ],
)
def test_vehicle_target_never_overrides_hold_conditions(changes, blocker):
    from energy_optimizer.solar_headroom_replay import (
        VehicleChargeTarget,
        replay_headroom,
    )

    target = VehicleChargeTarget.from_settings(
        target_percent=80, usable_kwh=60, weekend_departure="07:00"
    )
    value = target_day()
    value["observation"].update(changes)
    result = replay_headroom(value, charger_kw=6, vehicle_target=target)
    assert blocker in result["blockers"]
    assert result["action"] == "HOLD"
    assert result["next_ev_ac_kwh"] == result["next_export_kwh"] == 0


def test_vehicle_target_respects_lower_request_and_ignores_disconnected_soc():
    from energy_optimizer.solar_headroom_replay import (
        VehicleChargeTarget,
        replay_headroom,
    )

    value = target_day()
    target = VehicleChargeTarget(target_percent=80, usable_kwh=60)
    value["observation"]["ev_energy_required_kwh"] = 1.25
    mismatched = replay_headroom(value, charger_kw=6, vehicle_target=target)
    assert "ev_reserve_mismatch" in mismatched["blockers"]
    value["reserve"]["ev_demand_kwh"] = 1.25
    result = replay_headroom(value, charger_kw=6, vehicle_target=target)
    assert result["ev_target_budget_ac_kwh"] == 1.25
    assert result["ev_ac_kwh"] == 1
    assert "ev_request_limits_target" in result["reasons"]
    value = target_day()
    value["observation"].update(ev_plugged_in=False, ev_vehicle_soc_percent=None)
    result = replay_headroom(value, charger_kw=6, vehicle_target=target, ev_only=True)
    assert "ev_only_export_disabled" in result["blockers"]
    assert "ev_target_budget_ac_kwh" not in result


def test_ev_only_replay_uses_current_plug_state_without_an_export_limit():
    from energy_optimizer.solar_headroom_replay import headroom_report

    value = reviewed()
    limits = value["decision"]["constraint_snapshot_json"]
    del limits["maximum_export_power_w"]
    value["observation"].update(ev_plugged_in=False, ev_energy_required_kwh=0)
    value["reserve"]["ev_demand_kwh"] = 0
    parent = {k: v for k, v in value.items() if k != "review"}
    assert "power_limits_unknown" in replay(value)["blockers"]
    report = headroom_report([parent, value], charger_kw=6, ev_only=True)
    assert report["ev_only"] is True
    disconnected, connected = report["results"]
    assert disconnected["action"] == "HOLD"
    assert "ev_only_export_disabled" in disconnected["blockers"]
    assert connected["assumptions"]["ev_only"] is True
    assert connected["next_ev_ac_kwh"] == 0.5
    assert connected["assumptions"]["maximum_export_kw"] == 0
    assert connected["net_model_value_aud"] is None
    assert "maximum_export_power_w" not in limits


@pytest.mark.parametrize("missing", ["charge", "discharge"])
def test_ev_only_still_needs_both_battery_power_limits(missing):
    from energy_optimizer.solar_headroom_replay import replay_headroom

    value = recorded()
    limits = value["decision"]["constraint_snapshot_json"]
    limits["maximum_export_power_w"] = None
    if missing == "discharge":
        del limits["maximum_discharge_power_w"]
    else:
        items = value["decision"]["assumption_snapshot_json"]["items"]
        for item in items:
            if item["name"] == "maximum_grid_charge_power":
                item["value"] = 0
    result = replay_headroom(value, charger_kw=6, ev_only=True)
    assert result["action"] == "HOLD"
    assert "power_limits_unknown" in result["blockers"]
    assert result["next_ev_ac_kwh"] == result["next_export_kwh"] == 0


def test_five_minute_review_slices_original_forecast_and_respects_fresh_soc_and_need():
    value = reviewed()
    result = replay(value)
    assert result["next_interval_start_utc"] == (START + STEP * 2).isoformat()
    assert result["ev_ac_kwh"] == 1
    assert result["next_ev_ac_kwh"] == 0.5
    assert result["initial_energy_kwh"] == 16
    assert result["provenance"]["source_forecast_run_id"] == 2
    assert result["provenance"]["forecast_created_at_utc"] == START.isoformat()
    assert value["reserve"]["battery_energy_kwh"] == 26
    assert value["reserve"]["ev_demand_kwh"] == 6
    value["review"]["observation"]["battery_soc_percent"] = 20
    assert replay(value)["action"] == "HOLD"


def test_interim_review_responds_to_current_load_solar_and_unplugging():
    value = reviewed()
    obs = value["review"]["observation"]
    obs.update(house_consumption_w=7500)
    assert replay(value)["next_ev_ac_kwh"] == 0
    obs.update(house_consumption_w=1100, ev_plugged_in=False, ev_energy_required_kwh=0)
    sale = replay(value)
    assert sale["action"] == "EXPORT_BATTERY"
    assert sale["next_ev_ac_kwh"] == 0
    assert sale["next_export_kwh"] > 0
    obs["solcast_today_kwh_json"] = {"intervals": []}
    assert replay(value)["action"] == "HOLD"


@pytest.mark.parametrize(
    "change",
    [
        {"observed_at_utc": START + 2 * STEP},
        {"slot_utc": START},
        {"reprocessed_at_utc": START + STEP},
        {"pv_power_w": None},
        {"house_consumption_w": -1},
        {"ev_telemetry_fresh": False},
        {"battery_energy_estimate_kwh": 22},
        {"ev_plugged_in": None},
    ],
)
def test_invalid_interim_telemetry_does_not_repeat_an_earlier_offer(change):
    value = reviewed()
    value["review"]["observation"].update(change)
    result = replay(value)
    assert result["action"] == "HOLD"
    assert result["next_ev_ac_kwh"] == result["next_export_kwh"] == 0


def test_reviews_expire_and_never_override_broken_links():
    value = reviewed()
    value["reserve"]["forecast_run_id"] = 19
    assert replay(value)["action"] == "HOLD"
    value = reviewed()
    value["review"]["created_at_utc"] = START + 6 * STEP
    assert "forecast_review_expired_or_early" in replay(value)["blockers"]


@pytest.mark.parametrize("power,unit", [(6.6, "kW"), (6600, "W")])
def test_same_slot_station_reading_confirms_continuation_without_rewriting_history(
    power, unit
):
    from energy_optimizer.solar_headroom_replay import replay_headroom

    value = reviewed()
    latest = value["review"]
    obs = latest["observation"]
    obs.update(ev_charging_active=True, ev_power_w=None, house_consumption_w=7800)
    latest["charger_reading"] = {
        "slot_utc": START + STEP,
        "last_reported": START + STEP,
        "power": power,
        "unit": unit,
    }
    result = replay_headroom(value, charger_kw=6.6)
    assert result["next_ev_ac_kwh"] == pytest.approx(0.55)
    assert result["provenance"]["charger_power_w"] == 6600
    assert obs["ev_power_w"] is None
    assert replay_headroom(value, charger_kw=6)["action"] == "HOLD"


@pytest.mark.parametrize(
    "change",
    [
        {"last_reported": START - STEP},
        {"last_reported": START + STEP},
        {"slot_utc": START - STEP},
        {"unit": "kWh"},
        {"power": float("nan")},
        {"power": True},
        {"power": 6600},
    ],
)
def test_unplugged_sale_cannot_ignore_missing_or_conflicting_station_data(change):
    value = recorded()
    value["observation"].update(ev_plugged_in=False, ev_energy_required_kwh=0)
    value["reserve"]["ev_demand_kwh"] = 0
    sample = dict(slot_utc=START, last_reported=START, unit="W", power=0)
    value["charger_reading"] = sample
    assert replay(value)["action"] == "EXPORT_BATTERY"
    value["charger_reading"] = sample | change
    assert replay(value)["action"] == "HOLD"
    value["charger_reading"] = {}
    assert replay(value)["action"] == "HOLD"


def test_interim_review_requires_a_new_configured_station_sample():
    value = reviewed()
    value["charger_reading"] = dict(
        slot_utc=START, last_reported=START, power=0, unit="W"
    )
    assert "station_reading_unverified" in replay(value)["blockers"]
    latest = value["review"]
    sample = latest["charger_reading"] = dict(
        slot_utc=START + STEP,
        last_reported=latest["created_at_utc"] - timedelta(seconds=120),
        power=0,
        unit="W",
    )
    assert replay(value)["next_ev_ac_kwh"] > 0
    sample["last_reported"] -= timedelta(seconds=1)
    assert "station_reading_unverified" in replay(value)["blockers"]


def test_direct_charging_continues_only_after_accounting_for_the_open_interval():
    value = reviewed()
    obs = value["review"]["observation"]
    obs.update(ev_charging_active=True, ev_power_w=6000, house_consumption_w=7200)
    obs["ev_energy_required_kwh"] = 1
    result = replay(value)
    assert result["ongoing_ac_kwh"] == pytest.approx(6 * 280 / 3600)
    assert result["ev_ac_kwh"] == result["next_ev_ac_kwh"] == 0.5
    assert "direct_charging_confirmed" in result["reasons"]
    assert result["minimum_energy_kwh"] == pytest.approx(
        16 - (1.2 * (3600 * 2 - 320) / 3600 + 6 * 280 / 3600 + 0.5) / 0.95
    )
    obs["ev_energy_required_kwh"] = 0.8
    assert replay(value)["next_ev_ac_kwh"] == 0
    obs.update(
        ev_energy_required_kwh=1, ev_power_w=None, ev_vehicle_battery_power_w_raw=6000
    )
    assert replay(value)["action"] == "HOLD"
    obs.update(ev_power_w=6000, ev_plugged_in=False, ev_energy_required_kwh=0)
    assert replay(value)["action"] == "HOLD"


def test_replay_uses_only_linked_visible_inputs_and_preserves_battery_policy():
    value = recorded()
    result = replay(value)
    assert result["action"] == "CHARGE_EV"
    assert result["ev_ac_kwh"] == pytest.approx(6)
    assert result["provenance"]["source_decision_run_id"] == 42
    assert result["linked_reserve_kwh"] == 14
    assert result["reserve_kwh"] == 8
    assert "morning_departure" in result["reasons"]
    assert result["database_write_performed"] is False
    value["forecast"]["points"][0]["actual_value"] = 1e8
    value["observation"]["ev_vehicle_battery_power_w_raw"] = 11111
    assert replay(value) == result


def test_unplugged_sells_in_paid_windows_before_later_overflow_only():
    unplugged = Vehicle(False, True, False, False)
    slots = day()
    slots[0] = replace(slots[0], export_aud_per_kwh=-0.6)
    result = plan(vehicle=unplugged, slots=slots)
    assert result["action"] == "EXPORT_BATTERY"
    assert result["ev_ac_kwh"] == 0
    assert 0 < result["battery_export_kwh"] <= 10
    assert result["windows"][0]["start_utc"] > START.isoformat()
    assert result["net_model_value_aud"] > 0.25
    assert result["avoided_curtailment_kwh"] > 0
    assert {
        "battery_full_early",
        "solar_exceeds_storage_and_load",
        "curtailment_expected",
        "negative_feed_in",
        "strong_solar",
    } <= set(result["reasons"])
    assert result["minimum_energy_kwh"] >= 12
    assert result["extra_grid_import_kwh"] == 0
    assert result["recharged_at_utc"]


@pytest.mark.parametrize("ready", [None, START + timedelta(hours=8)])
def test_if_car_stays_prefer_direct_solar_and_avoid_negative_prices(ready):
    slots = [
        replace(s, export_aud_per_kwh=0.1) if i < 72 else s for i, s in enumerate(day())
    ]
    result = plan(vehicle=replace(WORK, ready_by_utc=ready), slots=slots)
    assert result["action"] == "CHARGE_EV"
    assert result["windows"][0]["start_utc"] == "2026-12-12T01:00:00+00:00"
    assert result["direct_solar_ac_kwh"] == pytest.approx(6)
    assert result["battery_to_ev_ac_kwh"] == 0
    assert result["ev_shortfall_ac_kwh"] == 0
    assert result["net_model_value_aud"] > 0
    assert "direct_solar_preferred" in result["reasons"]


@pytest.mark.parametrize(
    "case",
    [
        "late_cloud",
        "no_spill",
        "house_priority",
        "loss",
        "negative",
        "no_margin",
        "depleted",
        "missed",
    ],
)
def test_sunny_total_alone_never_triggers_discharge(case):
    changes = {}
    if case == "late_cloud":
        changes["slots"] = [replace(s, solar_p10_kw=0) for s in day()]
    elif case == "no_spill":
        changes["slots"] = [
            replace(s, household_kw=8) if i >= 24 else s for i, s in enumerate(day())
        ]
    elif case == "house_priority":
        changes["config"] = replace(CONFIG, maximum_discharge_kw=6)
    elif case in {"loss", "negative", "no_margin"}:
        changes["vehicle"] = Vehicle(False, True, True, False)
        price = {"loss": 0.2, "negative": -0.1, "no_margin": 0.01}[case]
        changes["slots"] = [replace(s, export_aud_per_kwh=price) for s in day()]
    elif case == "depleted":
        changes["initial_energy_kwh"] = 14
    elif case == "missed":
        changes["vehicle"] = replace(WORK, ready_by_utc=START - STEP)
    result = plan(**changes)
    assert result["action"] == "HOLD" and result["blockers"]
    assert not result["windows"]
