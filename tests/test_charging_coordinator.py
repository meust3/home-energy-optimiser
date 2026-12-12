"""Synthetic collector data and isolated SQLite, no Home Assistant calls."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from energy_optimizer.charging import Ledger
from energy_optimizer.charging_shadow import evening_protection
from energy_optimizer.collector import build_observation
from energy_optimizer.forecast_operations import (
    ForecastCoordinator,
    ForecastOperationsConfig,
)
from energy_optimizer.home_assistant_app import AppHealth
from energy_optimizer.persistence import open_repository
from energy_optimizer.shadow_decisioning import ShadowDecisionConfig

STAMP = datetime(2026, 8, 1, 2, 0, tzinfo=UTC)
NOW = STAMP + timedelta(seconds=20)


@pytest.mark.parametrize("enabled", [False, True])
def test_charging_advice_is_isolated_and_expires(
    config, healthy_states, tmp_path, monkeypatch, enabled
):
    url = f"sqlite+pysqlite:///{(tmp_path / 'coordinator.db').as_posix()}"
    repo = open_repository(url)
    repo.create_schema_for_tests()
    repo.save_observation(build_observation(healthy_states, config, observed_at=NOW))
    repo.close()
    health = AppHealth(900)
    calls = []

    def advisory(**args):
        calls.append(args)
        return dict(
            action="BATTERY", no_command_issued=True, execution_ready=False
        ), Ledger(NOW.date(), spent_aud=0.12)

    monkeypatch.setattr(
        "energy_optimizer.forecast_operations.charging_snapshot", advisory
    )
    coordinator = ForecastCoordinator(
        repository_factory=lambda: open_repository(url),
        collector_config=config,
        operations_config=ForecastOperationsConfig(
            enabled=True, solar_headroom_enabled=True, charging_advice_enabled=enabled
        ),
        shadow_config=ShadowDecisionConfig(enabled=True),
        health=health,
        clock=lambda: NOW,
    )
    assert coordinator.run_boundary(STAMP)
    repo = open_repository(url)
    try:
        (row,) = repo.shadow_decision_rows_read_only(limit=2)
        detail = repo.shadow_decision_detail_read_only(row["id"])
        assert detail["selected_action"] == "HOLD" and detail["no_command_issued"]
        assert "solar_headroom" not in detail["explanation_json"]
        if not enabled:
            assert not calls and coordinator._next_headroom_slot(NOW) is None
            assert "charging_advice" not in detail["explanation_json"]
            return
        assert detail["explanation_json"]["charging_advice"]["action"] == "BATTERY"
        assert coordinator._charging_ledger.spent_aud == 0.12
        slot = STAMP + timedelta(minutes=5)
        assert coordinator._next_headroom_slot(NOW) == slot
        assert coordinator._next_headroom_slot(STAMP + timedelta(minutes=25)) is None
        monkeypatch.setattr(health, "weather_collection_allowed", lambda at: False)
        coordinator._review_charging(slot)
        assert len(calls) == 1
        monkeypatch.setattr(health, "weather_collection_allowed", lambda at: True)
        coordinator._review_charging(slot + timedelta(seconds=20))
        assert len(calls) == 2 and calls[1]["ledger"].spent_aud == 0.12
        coordinator._review_charging(STAMP + timedelta(minutes=30))
        assert len(calls) == 2
        assert len(repo.shadow_decision_rows_read_only(limit=2)) == 1
        coordinator._run_guarded_boundary(STAMP)
        assert coordinator._charging_source is None
    finally:
        repo.close()


def test_overnight_protection_is_a_veto_only(config):
    cut = datetime(2026, 8, 1, 21, tzinfo=UTC)
    early = cut - timedelta(hours=3)
    coordinator = ForecastCoordinator(
        repository_factory=lambda: None,
        collector_config=config,
        operations_config=ForecastOperationsConfig(
            enabled=True, solar_headroom_enabled=True, charging_advice_enabled=True
        ),
        shadow_config=ShadowDecisionConfig(enabled=True),
        health=AppHealth(900),
    )
    hold = {"action": "HOLD"}
    ev = {"action": "CHARGE_EV"}
    assert coordinator._protect_morning(ev, early) == ev
    coordinator._charging_ledger = Ledger(NOW.date(), protect_until_utc=cut)
    assert coordinator._protect_morning(hold, early) == hold
    assert coordinator._protect_morning(ev, early) == {**ev, "two_low_solar_days": True}
    assert coordinator._protect_morning(ev, cut) == ev
    assert "two_low_solar_days" not in ev
    station = Mock()
    station.observation_as_of_read_only.return_value = prior_solar()
    coordinator._charging_ledger = None
    coordinator._restore_evening(station, early)
    coordinator._restore_evening(station, early + timedelta(minutes=30))
    station.observation_as_of_read_only.assert_called_once_with(
        datetime(2026, 8, 1, 13, 59, 59, tzinfo=UTC)
    )
    assert coordinator._protect_morning(ev, early)["two_low_solar_days"]
    assert coordinator._protect_morning(ev, cut) == ev


def prior_solar():
    stamp = datetime(2026, 8, 1, 13, 55, tzinfo=UTC)
    return dict(
        slot_utc=stamp,
        observed_at_utc=stamp + timedelta(seconds=4),
        solar_is_healthy=True,
        solcast_today_kwh_json={"estimate_kwh": 35},
        solcast_tomorrow_kwh_json={"estimate_kwh": 39.9},
    )


@pytest.mark.parametrize(
    "invalid",
    [
        {"solar_is_healthy": False},
        {"reprocessed_at_utc": NOW},
        {"observed_at_utc": NOW},
        {"solcast_today_kwh_json": {"estimate_kwh": 40}},
        {"solcast_tomorrow_kwh_json": {"estimate_kwh": float("nan")}},
        {"solcast_tomorrow_kwh_json": None},
    ],
)
def test_unverified_or_improved_evening_cannot_set_protection(invalid):
    assert (
        evening_protection(prior_solar() | invalid, STAMP + timedelta(hours=16)) is None
    )
