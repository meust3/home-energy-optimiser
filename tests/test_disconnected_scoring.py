"""Offline regression tests for the household-only disconnect exception."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from energy_optimizer.collector import build_observation
from energy_optimizer.context_collection import open_bounded_context_repository
from energy_optimizer.db import DatabaseRepository, create_database_engine
from energy_optimizer.db.models import (
    ArbitrageCapture,
    ArbitrageCommitWitness,
    ForecastPointScore,
    Observation,
)
from energy_optimizer.disconnected_scoring import SOURCE, UNKNOWN, capture_disconnection
from energy_optimizer.models import ForecastPoint, ForecastRun, HomeAssistantState

PREFIX = "sensor.ev_charger_test"


def test_read_only_station_lookup_opens_and_closes_its_own_session(monkeypatch):
    from energy_optimizer import ev_ha_socket
    from energy_optimizer.disconnected_scoring import station_reports

    events = []

    class ReadOnlySession:
        def __init__(self, token):
            assert token == "fixture"

        async def __aenter__(self):
            events.append("enter")
            return self

        async def station_snapshot(self, prefix):
            events.append(prefix)
            return []

        async def __aexit__(self, *args):
            events.append("exit")

    monkeypatch.setattr(ev_ha_socket, "CoreSocket", ReadOnlySession)
    assert station_reports(PREFIX, "fixture") == []
    assert events == ["enter", PREFIX, "exit"]


@pytest.fixture
def sample(config, healthy_states, now, tmp_path):
    config = config.model_copy(
        update={
            "ev_vehicle_enabled": True,
            "ev_vehicle_charging_entity_id": "binary_sensor.vehicle",
            "ev_chart_charger_prefix": PREFIX,
        }
    )
    states = dict(healthy_states)
    reports = []
    for suffix, value in (
        ("plug", "disconnected"),
        ("status", "available"),
        ("charging_power", "0.0"),
        ("switch", "off"),
    ):
        key = (
            f"{PREFIX}_{suffix}"
            if suffix != "switch"
            else "switch.ev_charger_test_start_charging"
        )
        attrs = {"unit_of_measurement": "kW"} if suffix == "charging_power" else {}
        states[key] = HomeAssistantState(
            entity_id=key,
            state=value,
            attributes=attrs,
            last_changed=now - timedelta(hours=3),
            last_updated=now - timedelta(hours=2),
        )
        reports.append(
            dict(
                entity_id=key,
                state=value,
                attributes=attrs,
                last_reported=(now - timedelta(seconds=33)).isoformat(),
            )
        )
    observation = build_observation(states, config, observed_at=now)
    assert observation.baseline_exclusion_reason == UNKNOWN
    url = f"sqlite+pysqlite:///{(tmp_path / 'scoring.db').as_posix()}"
    repository = DatabaseRepository(create_database_engine(url))
    repository.create_schema_for_tests()
    repository.save_observation(observation)

    def capture(snapshot=lambda prefix: reports):
        return capture_disconnection(
            observation,
            states,
            config,
            snapshot,
            lambda: open_bounded_context_repository(url),
            clock=lambda: now + timedelta(seconds=1),
        )

    return repository, observation, states, reports, capture


def issue(
    repository, start, source="scheduled_forecast_operations", alignment="full_5m_v1"
):
    return repository.save_forecast_run(
        ForecastRun(
            created_at_utc=start - timedelta(minutes=30),
            forecast_type="baseline_household_load",
            source=source,
            horizon_start_utc=start,
            horizon_end_utc=start + timedelta(minutes=5),
            model_version="test-model",
            metadata={"alignment_version": alignment, "training_policy": "fixed"},
            points=[
                ForecastPoint(
                    period_start_utc=start,
                    period_end_utc=start + timedelta(minutes=5),
                    expected_value=1000,
                    unit="W",
                )
            ],
        )
    )


def score(repository, now):
    repository.score_completed_forecast_points(
        now=now + timedelta(hours=1), delay_minutes=10
    )
    with repository.transaction() as s:
        return list(
            s.scalars(
                select(ForecastPointScore).order_by(
                    ForecastPointScore.forecast_point_id
                )
            )
        )


def test_station_score_only_for_scheduled_full_slots(sample, now, caplog):
    caplog.set_level("INFO", logger="energy_optimizer.db.repository")
    repository, observation, _, _, capture = sample
    start = observation.slot_utc
    run = issue(repository, start)
    assert capture()
    chart = repository.forecast_comparison_read_only(forecast_run_id=run)["points"][0]
    assert chart["actual_value"] == 1800 and chart["error_value"] == 800
    assert chart["actual_source"] == SOURCE

    def card():
        return repository.forecast_comparison_card_read_only(
            now=now + timedelta(hours=1),
            mode="live",
            forecast_type="baseline_household_load",
            model_version="test-model",
            alignment_version="full_5m_v1",
            training_policy="fixed",
        )["points"][0]

    pending = card()
    assert pending["health_eligible"] and pending["actual_value"] == 1800
    assert pending["actual_source"] == "observations_pending_score"
    issue(repository, start, source="offline")
    issue(repository, start, alignment="legacy_execution_time")
    good, other, legacy = score(repository, now)
    assert (
        caplog.messages.count(
            f"Household scores committed target={start.isoformat()} "
            f"source={SOURCE} points=1"
        )
        == 1
    )
    assert (
        good.health_eligible and good.actual_value == 1800 and good.signed_error == 800
    )
    assert good.metadata_json == {"eligible_sample_count": 1, "actual_source": SOURCE}
    assert not other.health_eligible and not legacy.health_eligible
    stored = card()
    assert stored["actual_source"] == "stored_score" and stored["health_eligible"]
    with repository.transaction() as s:
        row = s.get(Observation, start)
        assert (
            not row.baseline_training_eligible
            and row.baseline_exclusion_reason == UNKNOWN
        )
        assert row.ev_power_w is None and row.ev_charging_active is None
        assert row.ev_plugged_in is None and row.ev_telemetry_fresh is False
        assert row.house_consumption_w == 1800
        assert PREFIX not in str(s.scalar(select(ArbitrageCapture.body)))


@pytest.mark.parametrize(
    "field,bad",
    [
        (0, "connected"),
        (1, "charging"),
        (1, "unavailable"),
        (2, "0.001"),
        (2, "1e-500"),
        (2, "nan"),
        (2, "-1"),
        (3, "on"),
    ],
)
def test_conflicting_snapshot(sample, field, bad):
    _, _, _, reports, capture = sample
    reports[field]["state"] = bad
    assert not capture()


def test_commit_receipt_counts_distinct_targets_only_after_commit(
    sample, now, caplog, monkeypatch
):
    from contextlib import contextmanager

    repo, obs, _, _, capture = sample
    assert capture()
    for _ in range(2):
        issue(repo, obs.slot_utc)
    original = repo.transaction

    @contextmanager
    def rollback():
        with original() as session:
            yield session
            raise RuntimeError("test rollback")

    caplog.set_level("INFO", logger="energy_optimizer.db.repository")
    with monkeypatch.context() as patch:
        patch.setattr(repo, "transaction", rollback)
        with pytest.raises(RuntimeError, match="test rollback"):
            score(repo, now)
    assert "Household scores committed" not in caplog.text
    assert len(score(repo, now)) == 2
    assert caplog.text.count("Household scores committed") == 1
    assert f"source={SOURCE} points=2" in caplog.text


def test_report_must_not_predate_get_update(sample, now):
    _, _, states, _, capture = sample
    states[PREFIX + "_plug"].last_updated = now - timedelta(seconds=2)
    assert not capture()


def test_station_proof_cannot_reopen_an_already_scored_target(sample, now):
    repo, obs, _, _, capture = sample
    issue(repo, obs.slot_utc)
    before = score(repo, now)[0]
    assert not before.health_eligible and before.signed_error is None
    assert capture()
    after = score(repo, now)
    assert len(after) == 1 and not after[0].health_eligible
    assert after[0].metadata_json == before.metadata_json


def test_freshness_boundary_and_exact_station_identity(sample, now):
    _, _, _, reports, capture = sample
    reports[0]["last_reported"] = (now - timedelta(seconds=119)).isoformat()
    wrong = {**reports[0], "entity_id": "sensor.ev_charger_other_plug"}
    assert not capture(lambda _: [wrong, *reports[1:]])
    assert capture()


@pytest.mark.parametrize("index", range(4))
@pytest.mark.parametrize("offset", [None, -121, 1])
def test_every_signal_requires_its_own_fresh_report(sample, now, index, offset):
    _, _, _, reports, capture = sample
    reports[index]["last_reported"] = (
        (now + timedelta(seconds=offset)).isoformat() if offset is not None else None
    )
    assert not capture()


@pytest.mark.parametrize(
    "problem",
    [
        "connected",
        "positive",
        "missing",
        "transition",
        "vehicle",
        "wrong_unit",
        "duplicate",
        "timeout",
    ],
)
def test_fail_closed(sample, now, problem):
    repo, obs, states, reports, capture = sample
    plug = states[PREFIX + "_plug"]
    if problem == "connected":
        plug.state = "connected"
    elif problem == "positive":
        states[PREFIX + "_charging_power"].state = "0.1"
    elif problem == "missing":
        del states[PREFIX + "_status"]
    elif problem == "transition":
        plug.last_updated = plug.last_changed = now - timedelta(seconds=299)
    elif problem == "vehicle":
        states["binary_sensor.vehicle"] = plug.model_copy(update={"state": "on"})
    elif problem == "wrong_unit":
        reports[2]["attributes"] = {"unit_of_measurement": "A"}
    elif problem == "duplicate":
        reports.append(reports[0])

    def snapshot(prefix):
        if problem == "timeout":
            raise TimeoutError
        return reports

    assert not capture(snapshot)
    issue(repo, obs.slot_utc)
    result = score(repo, now)[0]
    assert not result.health_eligible and result.signed_error is None


@pytest.mark.parametrize(
    "problem",
    [
        "no_witness",
        "corrupt",
        "changed",
        "session",
        "unhealthy",
        "fresh",
        "power",
        "inferred",
    ],
)
def test_proof_never_overrules_other_exclusions(sample, now, problem):
    repo, obs, _, _, capture = sample
    assert capture()
    with repo.transaction() as s:
        row = s.get(Observation, obs.slot_utc)
        if problem == "no_witness":
            s.delete(s.scalar(select(ArbitrageCommitWitness)))
        elif problem == "corrupt":
            s.scalar(select(ArbitrageCapture)).body_sha256 = "x" * 64
        elif problem == "changed":
            row.collected_at_utc += timedelta(seconds=1)
        elif problem == "session":
            row.ev_session_id = "annotation"
        elif problem == "unhealthy":
            row.telemetry_is_healthy = False
        elif problem == "fresh":
            row.ev_telemetry_fresh = True
        elif problem == "power":
            row.ev_power_w = 100
        elif problem == "inferred":
            row.baseline_exclusion_reason = "inferred_ev_session_high_power_unknown"
    issue(repo, obs.slot_utc)
    assert not score(repo, now)[0].health_eligible
