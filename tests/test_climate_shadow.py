from datetime import UTC, datetime, timedelta

from energy_optimizer import climate_shadow as climate

ISSUE = datetime(2026, 12, 12, 1, 30, tzinfo=UTC)  # Saturday, 11:30 Brisbane
H = timedelta(hours=1)


def test_mode_is_only_a_proxy_and_idle_overrides_it():
    def evidence(action=None):
        readings = [
            dict(
                source=dict(entity_id="climate.test", quantity=key, scope="indoor"),
                value=value,
                availability="valid",
                ha_last_updated=ISSUE.isoformat(),
            )
            for key, value in (("activity", action), ("mode", "cool"))
            if value
        ]
        row = climate.Context(ISSUE, ISSUE, ISSUE, ISSUE, {"readings": readings})
        return climate.prepare(ISSUE, [row])

    assert evidence().cooling_evidence == "mode_only"
    assert evidence("cooling").cooling_evidence == "reported_cooling"
    assert evidence("idle").cooling is False
    assert evidence("idle").cooling_evidence == "inactive"


def test_hot_forecast_anticipates_humid_afternoon_without_stacking():
    target = ISSUE + 4 * H

    def value(temp, humidity, current=1500):
        inputs = climate.Inputs(
            home=True, outlook=(climate.Hour(target, temp, humidity),)
        )
        return climate.predict(ISSUE, target, 1500, current, inputs)

    assert value(23, 90) == 1500
    assert 1500 < value(31, 40) < value(31, 85) <= 2500
    assert value(31, 85, 2500) == 2500


def test_accumulated_heat_carries_into_evening_and_then_expires():
    def forecast(day=0, hours=5, **changes):
        at = ISSUE + day * 24 * H + 4 * H
        data = dict(home=True, temperature=25, cooling=True, gap=4, heat=12)
        return climate.predict(
            at, at + hours * H, 1500, 1500, climate.Inputs(**(data | changes))
        )

    assert 1500 < forecast(1) < forecast()
    assert 1500 < forecast(home=None) < forecast()
    assert 1500 < forecast(gap=0) < forecast()
    assert forecast(home=False) == forecast(heat=0) == forecast(hours=7) == 1500
    assert forecast(temperature=31, heat=0) > 1500
    assert forecast(cooling=False, home=None) == 1500


def test_replay_uses_only_confirmed_context_and_native_weather_available_at_issue():
    at = ISSUE - timedelta(minutes=5)

    def reading(domain, key, value, report=at):
        return dict(
            source=dict(
                scope="remote_weather" if domain == "weather" else "indoor",
                entity_id=domain + ".example",
                quantity=key,
            ),
            ha_last_reported=report.isoformat(),
            value=value,
            availability="valid",
        )

    body = dict(
        readings=[
            reading("weather", "temperature", 32),
            reading("weather", "humidity", 77, ISSUE + H),
            reading("climate", "mode", "cool"),
            reading("climate", "temperature", 26),
            reading("climate", "setpoint", 23),
        ],
        weather_snapshot_id="v1",
        weather_receipt={"cache_success_utc": at.isoformat()},
    )

    def row(slot, confirmed=ISSUE):
        return climate.Context(slot, at, at, confirmed, body)

    weather = dict(
        cache_success_utc=at.isoformat(),
        received_at_utc=at.isoformat(),
        points=[
            dict(
                target_utc=(ISSUE + 4 * H).isoformat(),
                values=dict(
                    temperature=dict(value=34, unit="°C"),
                    humidity=dict(value=71, unit="%"),
                ),
            )
        ],
    )
    snapshot = climate.Snapshot("v1", at, at, weather)
    assert climate.prepare(ISSUE, [row(at, ISSUE + H)], snapshot) == climate.Inputs()
    data = climate.prepare(ISSUE, [row(at)], snapshot)
    assert (
        data.temperature == 32
        and data.humidity is None
        and data.cooling
        and data.gap == 3
    )
    assert data.outlook == (climate.Hour(ISSUE + 4 * H, 34, 71),)
    assert not climate.prepare(
        ISSUE, [row(at)], climate.Snapshot("v1", at, ISSUE + H, weather)
    ).outlook
    assert not climate.prepare(
        ISSUE, [row(at)], climate.Snapshot("v2", at, at, weather)
    ).outlook


def test_only_aggregate_presence_survives_and_heat_uses_distinct_completed_slots():
    from energy_optimizer.forecast_context import ContextMapping, collect_context
    from energy_optimizer.models import HomeAssistantState

    at = ISSUE + 3 * H
    mapping = ContextMapping(version="test", effective_from_utc=ISSUE, sources=())
    assert "zone.home" in mapping.entity_ids

    def row(n, age=0, state="3"):
        stamp = at - timedelta(minutes=n * 5)
        reported = stamp - age * H
        zone = HomeAssistantState(
            entity_id="zone.home",
            state=state,
            last_updated=reported,
            last_changed=reported,
            attributes={"persons": ["private-name"]},
        )
        body = collect_context(
            {"zone.home": zone}, mapping, slot=stamp, receipt=stamp
        ).model_dump(mode="json")
        assert "private-name" not in str(body)
        body["readings"] = [
            dict(
                source=dict(
                    scope="remote_weather",
                    entity_id="weather.fake",
                    quantity="temperature",
                ),
                ha_last_reported=stamp.isoformat(),
                value=33,
                availability="valid",
            )
        ]
        return climate.Context(stamp, stamp, stamp, stamp, body)

    data = climate.prepare(at, [row(1), row(2), row(2), row(0)])
    assert data.heat == 1 and data.home is True
    assert climate.prepare(at, [row(0, state="0")]).home is False
    assert climate.prepare(at, [row(0, age=3)]).home is None
    assert climate.prepare(at, [row(0, state="unavailable")]).home is None


def test_replay_uses_weather_during_unmetered_charging_and_preserves_clean_load():
    at = ISSUE + H
    points = [(at, 1500, 2250)]
    data = climate.Inputs(temperature=29, home=True, charging="unmetered")
    assert 1500 < climate.replay(ISSUE, points, "delayed", data)[0] < 2250
    assert climate.replay(ISSUE, points, "fresh", data) == [2250]
    metered = climate.Inputs(temperature=29, home=True, charging="direct")
    assert climate.replay(ISSUE, points, "delayed", metered) == [2250]
    assert climate.replay(ISSUE, points, "issued", data) == climate.replay(
        ISSUE, points, "delayed", data
    )


def test_record_loads_the_linked_issued_hourly_forecast_and_requires_witness(
    tmp_path, config, healthy_states, monkeypatch
):
    from energy_optimizer import household_shadow
    from energy_optimizer.arbitrage.capture import CaptureRepository
    from energy_optimizer.collector import build_observation
    from energy_optimizer.context_repository import ContextRepository
    from energy_optimizer.forecast_context import (
        ContextMapping,
        WeatherCacheSource,
        collect_context,
    )
    from energy_optimizer.models import ForecastPoint, ForecastRun, HomeAssistantState
    from energy_optimizer.persistence import open_repository

    repo = open_repository(f"sqlite:///{(tmp_path/'shadow.db').as_posix()}")
    repo.create_schema_for_tests()
    at = ISSUE - timedelta(minutes=5)
    first = ISSUE + timedelta(minutes=5)
    target = ISSUE + 4 * H

    def state(entity, value, **attrs):
        return HomeAssistantState(
            entity_id=entity,
            state=value,
            last_changed=at,
            last_updated=at,
            attributes=attrs,
        )

    try:
        obs = build_observation(healthy_states, config, observed_at=at)
        repo.save_observation(obs)
        cache = WeatherCacheSource(
            entity_id="sensor.cache",
            weather_entity_id="weather.test",
            provider="test",
            integration="test",
        )
        mapping = ContextMapping(
            version="test", effective_from_utc=at, weather_cache=cache
        )
        states = {
            "zone.home": state("zone.home", "2"),
            "sensor.cache": state(
                "sensor.cache",
                "ready",
                cache_success_utc=at.isoformat(),
                forecast_type="hourly",
                provider="test",
                integration="test",
                weather_entity_id="weather.test",
                units={"temperature": "°C", "humidity": "%"},
                forecast=[
                    dict(datetime=target.isoformat(), temperature=33, humidity=87)
                ],
            ),
        }
        batch = collect_context(states, mapping, slot=at, receipt=at)
        assert batch.weather
        ContextRepository(repo).save(batch, recorded_at=at)
        captures = CaptureRepository(repo)
        captures.save(
            origin=at.isoformat(), kind="source", at=at, body={}, clock=lambda: at
        )
        run = ForecastRun(
            created_at_utc=ISSUE,
            horizon_start_utc=first,
            horizon_end_utc=target + H,
            model_version=climate.PROFILE_VERSION,
            forecast_type="baseline_household_load",
            source="scheduled_forecast_operations",
            metadata={
                "alignment_version": "full_5m_v1",
                "training_policy": "verified_preferred",
            },
            points=[
                ForecastPoint(
                    period_start_utc=t,
                    period_end_utc=t + H / 12,
                    unit="W",
                    expected_value=1000,
                )
                for t in (first, target)
            ],
        )
        monkeypatch.setattr(household_shadow, "read_inputs", lambda *args: ({}, {}))
        result = climate.issue_forecast(
            run,
            lambda: open_repository(f"sqlite:///{(tmp_path/'shadow.db').as_posix()}"),
        )
        assert result.points[1].expected_value > 1000
        assert result.metadata["climate"]["home"] is True
        assert result.metadata["climate"]["hourly_count"] == 1
        assert (
            result.points[1].metadata["profile_w"]
            == run.points[1].expected_value
            == 1000
        )
        times = iter((ISSUE, first))
        climate.record_profile(repo, result, 2, times.__next__)
        assert household_shadow.read_pair(repo, 2) is None
    finally:
        repo.close()
