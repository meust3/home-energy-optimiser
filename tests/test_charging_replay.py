"""Offline replay of independent observations with one daily charging allowance."""

import io
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from energy_optimizer.charging import Ledger
from energy_optimizer.charging_replay import replay_bundle, replay_charging


def test_no_observations_cannot_be_treated_as_a_successful_replay():
    with pytest.raises(ValueError, match="snapshots"):
        replay_charging([])


def sample(**updates):
    return {
        "at_utc": "2026-12-12T05:55:00Z",
        "observed_at_utc": "2026-12-12T05:55:00Z",
        "issued_at_utc": "2026-12-12T05:55:00Z",
        "quote_end_utc": "2026-12-12T06:00:00Z",
        "battery_kwh": 5,
        "solar_kw": 0,
        "site_kw": 0,
        "import_rate": 0.1,
        "export_rate": 0.03,
        "healthy": True,
        "intervals": [],
        **updates,
    }


def test_replay_refuses_a_second_decision_for_the_same_brisbane_slot():
    duplicate = sample(at_utc="2026-12-12T15:59:30+10:00")
    with pytest.raises(ValueError, match="slot"):
        replay_charging([sample(), duplicate])


def test_five_minutes_at_ten_cents_records_advice_and_gross_cost():
    report = replay_charging([sample()])
    assert report["action_counts"] == {"BATTERY": 1}
    assert report["no_command_issued"] is True
    assert report["execution_ready"] is False
    (row,) = report["results"]
    assert row["battery_ac_kwh"] == pytest.approx(7 / 12)
    assert row["cost_aud"] == pytest.approx(0.0583333333)
    assert row["ledger"]["day"] == "2026-12-12"
    assert row["ledger"]["spent_aud"] == pytest.approx(0.0583333333)
    assert row["reasons"]


def earlier():
    stamp = "2026-12-12T05:50:00Z"
    return sample(
        at_utc=stamp,
        observed_at_utc=stamp,
        issued_at_utc=stamp,
        quote_end_utc="2026-12-12T05:55:00Z",
        intervals=[
            {
                "start_utc": "2026-12-12T05:55:00Z",
                "solar_p50_kw": 0,
                "solar_p10_kw": 0,
                "demand_kw": 0,
                "import_rate": 0.1,
                "export_rate": 0.03,
            }
        ],
    )


def test_only_the_remaining_four_cents_can_be_allocated_once():
    opening = Ledger(date(2026, 12, 12), spent_aud=2.46, imported_kwh=20)
    result = replay_charging([earlier(), sample()], opening=opening)
    first, last = result["results"]
    assert first["cost_aud"] == pytest.approx(0.04)
    assert last["action"] == "HOLD"
    assert last["cost_aud"] == 0
    assert last["ledger"]["spent_aud"] == pytest.approx(2.50)
    assert last["ledger"]["imported_kwh"] == pytest.approx(20.4)


def test_exceptional_total_must_be_explicit_on_replay_and_resume():
    opening = Ledger(date(2026, 12, 12), spent_aud=3.06, imported_kwh=24)
    # A complete 4 pm to 5 am forecast would exhaust the available battery.
    afternoon = earlier()
    start = datetime(2026, 12, 12, 6, tzinfo=UTC)
    afternoon["intervals"].extend(
        dict(
            afternoon["intervals"][0],
            start_utc=(start + timedelta(minutes=minutes)).isoformat(),
            demand_kw=2,
        )
        for minutes in range(0, 13 * 60, 5)
    )
    first, last = replay_charging(
        [afternoon, sample()], opening=opening, exceptional_budget_aud=3.10
    )["results"]
    assert first["exceptional_spend_aud"] == pytest.approx(0.04)
    assert first["cost_aud"] == pytest.approx(0.04)
    assert last["cost_aud"] == 0
    assert last["ledger"]["spent_aud"] == pytest.approx(3.10)
    bundle = {"opening": first["ledger"], "snapshots": [sample()]}
    with pytest.raises(ValueError, match="opening"):
        replay_bundle(bundle)
    with pytest.raises(ValueError, match="opening"):
        replay_bundle(dict(bundle, exceptional_budget_aud=3.09))
    resumed = replay_bundle(dict(bundle, exceptional_budget_aud=3.10))
    assert resumed["results"] == [last]


def test_resume_refuses_a_slot_already_charged_to_the_opening_ledger():
    opening = Ledger(
        date(2026, 12, 12), last_slot_utc=datetime(2026, 12, 12, 5, 55, tzinfo=UTC)
    )
    with pytest.raises(ValueError, match="slot"):
        replay_charging([sample()], opening=opening)


@pytest.mark.parametrize(
    "field, value",
    [
        ("at_utc", "2026-12-12T05:55:00"),
        ("observed_at_utc", None),
        ("intervals", {}),
        ("healthy", 1),
        ("battery_kwh", True),
        ("import_rate", float("nan")),
        ("manual", "false"),
        ("unknown", 1),
        ("vehicle", {"plugged": "false"}),
        ("household_kw", False),
        (
            "solar_pair",
            {
                "observed_at_utc": "2026-12-12T05:55:00Z",
                "healthy": 1,
                "today_kwh": 25,
                "tomorrow_kwh": 25,
            },
        ),
        (
            "discretionary",
            {
                "ev_ac_kwh": False,
                "export_ac_kwh": 0,
                "home_need_kwh": 1,
                "reserve_kwh": 2,
            },
        ),
    ],
)
def test_bad_json_types_are_not_silently_coerced(field, value):
    with pytest.raises(ValueError):
        replay_charging([sample(**{field: value})])


def test_brisbane_midnight_resets_budget_and_latch_even_if_the_site_is_unhealthy():
    (before,) = replay_charging([earlier()])["results"]
    opening = dict(
        before["ledger"],
        spent_aud=2.5,
        imported_kwh=30,
        armed=True,
        protect_until_utc="2026-12-12T21:00:00Z",
    )
    assert opening["history"]
    at = "2026-12-12T14:00:00Z"
    midnight = sample(
        at_utc=at,
        issued_at_utc=at,
        observed_at_utc=at,
        quote_end_utc="2026-12-12T14:05:00Z",
        healthy=False,
    )
    bundle = json.loads(json.dumps({"opening": opening, "snapshots": [midnight]}))
    (row,) = replay_bundle(bundle)["results"]
    assert row["action"] == "BLOCKED"
    assert row["ledger"] == {
        "day": "2026-12-13",
        "spent_aud": 0,
        "imported_kwh": 0,
        "armed": False,
        "last_slot_utc": "2026-12-12T14:00:00+00:00",
        "protect_until_utc": "2026-12-12T21:00:00+00:00",
        "history": [],
    }


@pytest.mark.parametrize(
    "opening",
    [
        Ledger(date(2026, 12, 13)),
        Ledger(date(2026, 12, 12), imported_kwh=-1),
        Ledger(date(2026, 12, 12), imported_kwh=31),
        Ledger(date(2026, 12, 12), spent_aud=2.51, imported_kwh=30),
        Ledger(date(2026, 12, 12), spent_aud=0.20),
        Ledger(date(2026, 12, 12), spent_aud=float("nan")),
        Ledger(date(2026, 12, 12), armed="true"),
        Ledger(date(2026, 12, 12), protect_until_utc="2026-12-12T21:00:00Z"),
        Ledger(date(2026, 12, 12), protect_until_utc=datetime(2026, 12, 12, 21)),
        Ledger(date(2026, 12, 12), last_slot_utc=datetime(2026, 12, 12, 5, 50)),
        Ledger(
            date(2026, 12, 12), last_slot_utc=datetime(2026, 12, 11, 5, 50, tzinfo=UTC)
        ),
        Ledger(
            date(2026, 12, 12), last_slot_utc=datetime(2026, 12, 12, 5, 49, tzinfo=UTC)
        ),
    ],
)
def test_untrusted_opening_ledger_never_grants_a_new_allowance(opening):
    with pytest.raises(ValueError, match="opening"):
        replay_charging([sample()], opening=opening)


@pytest.fixture
def replay_cli(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    from replay_charging import main

    return main


def test_json_replay_can_resume_from_a_previous_result_without_spending_twice(
    replay_cli, monkeypatch, capsys
):

    booking = replay_charging(
        [earlier()], opening=Ledger(date(2026, 12, 12), imported_kwh=29.9)
    )
    ledger = booking["results"][0]["ledger"]
    bundle = {"snapshots": [sample()], "opening": ledger}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bundle)))
    assert replay_cli(["-"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["action_counts"] == {"HOLD": 1}
    assert report["results"][0]["ledger"]["imported_kwh"] == pytest.approx(30)


def test_cli_rejects_duplicate_ledger_amounts_before_replay(
    replay_cli, monkeypatch, capsys
):

    text = (
        '{"opening":{"day":"2026-12-12","imported_kwh":30,"imported_kwh":0},"snapshots":['
        + json.dumps(sample())
        + "]}"
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    with pytest.raises(SystemExit) as error:
        replay_cli(["-"])
    assert error.value.code == 2
    assert not capsys.readouterr().out


def test_credited_ev_energy_uses_daily_volume_but_does_not_refund_previous_spend():
    car = {
        "plugged": True,
        "home": True,
        "idle": True,
        "fresh": True,
        "target_remaining_ac_kwh": 3,
    }
    opening = Ledger(date(2026, 12, 12), spent_aud=2.5, imported_kwh=20)
    snap = sample(
        import_rate=-0.03,
        vehicle=car,
        battery_kwh=2,
        intervals=[
            dict(
                start_utc="2026-12-12T06:00:00Z",
                solar_p10_kw=0,
                solar_p50_kw=0,
                demand_kw=8,
                import_rate=0.30,
                export_rate=0.04,
            )
        ],
    )
    report = replay_charging([snap], opening=opening)
    (row,) = report["results"]
    assert row["action"] == "EV"
    assert row["battery_ac_kwh"] == 0 and not row["concurrent_recovery"]
    assert row["ev_ac_kwh"] == pytest.approx(7 / 12)
    assert row["credit_aud"] == pytest.approx(0.0175)
    assert row["ledger"]["spent_aud"] == 2.5
    assert row["ledger"]["imported_kwh"] == pytest.approx(20 + 7 / 12)
    assert report["synthetic_replay"] is True
    assert report["database_write_performed"] is False
    assert report["snapshot_count"] == 1


def test_concurrent_recovery_in_replay_requires_verified_unused_import_capacity():
    car = dict(
        plugged=True, home=True, idle=False, fresh=True, target_remaining_ac_kwh=8
    )
    cap = dict(
        observed_at_utc="2026-12-12T15:55:00+10:00",
        ev_kw=6.6,
        max_extra_import_kw=8.4,
        verified=True,
    )
    site = sample(vehicle=car, site_kw=7.2, household_kw=0.6, concurrent=cap)
    (row,) = replay_bundle({"snapshots": [site]})["results"]
    assert row["action"] == "BATTERY" and row["concurrent_recovery"] is True
    assert row["ev_ac_kwh"] == 0
    assert row["battery_ac_kwh"] == pytest.approx(0.1)
    assert row["ledger"]["imported_kwh"] == pytest.approx(0.7)
    assert row["ledger"]["spent_aud"] == pytest.approx(0.07)
    assert cap["observed_at_utc"].endswith("+10:00")
    cap["verified"] = False
    assert replay_charging([site])["action_counts"] == {"BLOCKED": 1}
    cap["verified"] = 1
    with pytest.raises(ValueError, match="snapshot at index 0"):
        replay_charging([site])


@pytest.mark.parametrize("hour", [18, 19])
def test_replay_reserves_later_morning_ev_demand_without_charging_it_now(hour):
    at = f"2026-12-12T{hour}:00:00Z"
    need = dict(observed_at_utc=at, expected_ev_ac_kwh=3.8, verified=True)
    snap = sample(
        at_utc=at,
        observed_at_utc=at,
        issued_at_utc=at,
        quote_end_utc=f"2026-12-12T{hour}:05:00Z",
        battery_kwh=14,
        morning_need=need,
        discretionary=dict(
            ev_ac_kwh=3, export_ac_kwh=0, home_need_kwh=1, reserve_kwh=8
        ),
    )
    (row,) = replay_bundle({"snapshots": [snap]})["results"]
    assert row["later_ev_reserve_kwh"] == pytest.approx(4)
    assert row["discretionary"]["ev_ac_kwh"] == pytest.approx(0.95)
    assert row["ledger"]["imported_kwh"] == 0
    assert row["action"] == "HOLD" and row["no_command_issued"]
    need["verified"] = False
    assert replay_charging([snap])["action_counts"] == {"BLOCKED": 1}
    need["verified"] = "true"
    with pytest.raises(ValueError, match="snapshot at index 0"):
        replay_charging([snap])


def test_blocked_slot_keeps_protection_without_reusing_old_trend_samples():
    (row,) = replay_charging([earlier()])["results"]
    opening = dict(row["ledger"], protect_until_utc="2026-12-12T21:00:00+00:00")
    (blocked,) = replay_bundle(
        {"opening": opening, "snapshots": [sample(healthy=False)]}
    )["results"]
    assert blocked["action"] == "BLOCKED"
    assert blocked["ledger"] == dict(
        opening, last_slot_utc="2026-12-12T05:55:00+00:00", history=[]
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"forecast_kw": [True]},
        {"forecast_kw": [float("nan")]},
        {"forecast_kw": [10**400]},
        {"forecast_kw": [-1]},
        {"forecast_kw": []},
        {"forecast_kw": [0] * 85},
        {"household_kw": -1},
        {"solar_kw": -1},
        {"next_demand_kw": False},
        {"slot_utc": "2026-12-12T05:50:01Z"},
        {"slot_utc": "2026-12-11T05:50:00Z"},
        {"slot_utc": "2026-12-12T05:55:00Z", "forecast_kw": [], "next_demand_kw": None},
        {"slot_utc": "2026-12-12T05:50:00"},
        {"extra": 0},
    ],
)
def test_invalid_opening_reading_cannot_influence_solar_trends(changes):
    (row,) = replay_charging([earlier()])["results"]
    opening = row["ledger"]
    opening["history"][0].update(changes)
    with pytest.raises(ValueError, match="opening"):
        replay_bundle({"opening": opening, "snapshots": [sample()]})


@pytest.mark.parametrize("minutes", [[50, 50], [50, 45], list(range(15, 55, 5))])
def test_opening_history_is_ordered_and_limited_to_seven_readings(minutes):
    (row,) = replay_charging([earlier()])["results"]
    opening = row["ledger"]
    (item,) = opening["history"]
    opening["history"] = [
        dict(
            item,
            slot_utc=f"2026-12-12T05:{minute}:00Z",
            forecast_kw=[0] * ((55 - minute) // 5),
        )
        for minute in minutes
    ]
    with pytest.raises(ValueError, match="opening"):
        replay_bundle({"opening": opening, "snapshots": [sample()]})


@pytest.mark.parametrize(
    "end",
    [
        "2026-12-12T20:59:00Z",
        "2026-12-13T21:00:00Z",
        "2026-12-12T21:00:00",
        True,
    ],
)
def test_opening_protection_must_end_at_seven_brisbane_on_this_or_next_day(end):
    ledger = {"day": "2026-12-12", "protect_until_utc": end}
    with pytest.raises(ValueError, match="opening"):
        replay_bundle({"opening": ledger, "snapshots": [sample()]})


def low_solar(**updates):
    return {
        "observed_at_utc": "2026-12-12T05:50:00Z",
        "today_kwh": 25,
        "tomorrow_kwh": 25,
        "healthy": True,
        **updates,
    }


def test_resumed_solar_protection_and_forecast_history_match_uninterrupted_replay():
    first = dict(earlier(), solar_pair=low_solar(), site_kw=1.5, household_kw=1.0)
    last = sample(solar_pair=None, household_kw=None)
    prior, expected = replay_charging([first, last])["results"]
    bundle = {"opening": prior["ledger"], "snapshots": [last]}
    (resumed,) = replay_bundle(json.loads(json.dumps(bundle)))["results"]
    assert resumed == expected
    assert "two_low_solar_days" in resumed["solar_risks"]
    assert resumed["reserve_kwh"] == 8
    assert resumed["ledger"]["protect_until_utc"] == "2026-12-12T21:00:00+00:00"
    assert resumed["ledger"]["history"][0]["household_kw"] == 1.0
    assert resumed["ledger"]["history"][1]["household_kw"] is None


def test_morning_offer_resumes_overnight_protection_after_midnight():
    (first,) = replay_charging([sample(solar_pair=low_solar())])["results"]
    at = "2026-12-12T19:00:00Z"
    morning = sample(
        at_utc=at,
        issued_at_utc=at,
        observed_at_utc=at,
        quote_end_utc="2026-12-12T19:05:00Z",
        discretionary={
            "ev_ac_kwh": 0,
            "export_ac_kwh": 0.5,
            "home_need_kwh": 0.5,
            "reserve_kwh": 2,
        },
    )
    bundle = {"opening": first["ledger"], "snapshots": [morning]}
    (row,) = replay_bundle(json.loads(json.dumps(bundle)))["results"]
    assert row["ledger"]["day"] == "2026-12-13"
    assert row["ledger"]["spent_aud"] == 0
    assert row["ledger"]["history"] == []
    assert row["reserve_kwh"] == 8
    assert "two_low_solar_days" in row["solar_risks"]
    assert row["discretionary"] == dict(
        morning["discretionary"], export_ac_kwh=0, reserve_kwh=8
    )
