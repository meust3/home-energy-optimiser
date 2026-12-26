"""Validate and run the collector inside a Home Assistant App."""

import logging
import os
import signal
import threading
from pathlib import Path

import run_collector

from energy_optimizer.ai_app import app_ai_environment
from energy_optimizer.config import load_config
from energy_optimizer.context_collection import open_bounded_context_repository
from energy_optimizer.db.redaction import display_database_url
from energy_optimizer.disconnected_scoring import station_reports
from energy_optimizer.ev_audit import decision_log
from energy_optimizer.forecast_operations import (
    ForecastCoordinator,
    ForecastOperationsConfig,
)
from energy_optimizer.home_assistant_app import (
    HEALTH_PORT,
    AppHealth,
    app_environment,
    load_app_options,
    redact_runtime_error,
    start_dashboard_server,
    validate_startup,
)
from energy_optimizer.logging_config import configure_logging
from energy_optimizer.persistence import open_bounded_forecast_repository
from energy_optimizer.shadow_decisioning import ShadowDecisionConfig
from energy_optimizer.weather.app import build_weather_collector

LOGGER = logging.getLogger(__name__)
EV_DECISION_LOG = Path("/data/ev-session/decisions.jsonl")


def main() -> int:
    configure_logging()
    options = None
    try:
        options = load_app_options()
        with decision_log(EV_DECISION_LOG):
            return _run(options)
    except Exception as exc:
        database_password = (
            options.db_password.get_secret_value() if options is not None else None
        )
        LOGGER.error(
            "Home Assistant App startup failed: %s",
            redact_runtime_error(
                exc,
                database_password,
                os.getenv("SUPERVISOR_TOKEN"),
                (
                    options.weather_openweather_api_key.get_secret_value()
                    if options is not None
                    else None
                ),
            ),
        )
        return 1


def _run(options) -> int:
    # Local files only. Optional AI never participates in collector startup checks.
    os.environ.update(app_ai_environment())
    environment = app_environment(options)
    os.environ.update(environment)
    config = load_config(env_file=None)
    LOGGER.info(
        "Starting Home Assistant App with %s",
        display_database_url(environment["DATABASE_URL"]),
    )
    LOGGER.info(
        "Power-flow configuration grid_sign=%s battery_sign=%s "
        "sign_confidence=%s supporting_samples=%s balance_tolerance_w=%s",
        options.grid_power_sign,
        options.battery_power_sign,
        options.sign_convention_confidence,
        options.sign_convention_supporting_samples,
        options.balance_tolerance_w,
    )
    validate_startup(
        database_url=environment["DATABASE_URL"],
        ha_url=config.ha_url,
        ha_token=config.ha_token,
        request_timeout_seconds=config.request_timeout_seconds,
    )
    LOGGER.info(
        "Startup validation passed: PostgreSQL revision, application readiness, "
        "and read-only Home Assistant entity access"
    )
    health = AppHealth(
        options.health_max_observation_age_seconds,
        grid_power_sign=options.grid_power_sign,
        battery_power_sign=options.battery_power_sign,
        sign_convention_confidence=options.sign_convention_confidence,
        sign_convention_supporting_samples=options.sign_convention_supporting_samples,
        balance_tolerance_w=options.balance_tolerance_w,
    )
    health.forecast_point_retention_days = options.forecast_point_retention_days
    health.forecast_run_retention_days = options.forecast_run_retention_days
    health.retention_enabled = options.retention_enabled
    health.timezone = options.timezone
    health.demand_training_policy = options.demand_training_policy
    health.calibration_window_days = options.calibration_window_days
    health.calibration_min_complete_days = options.calibration_min_complete_days
    health.calibration_complete_day_coverage_percent = (
        options.calibration_complete_day_coverage_percent
    )
    health.calibration_min_weekday_days = options.calibration_min_weekday_days
    health.calibration_min_weekend_days = options.calibration_min_weekend_days
    validator = None
    if options.ev_validation_start:
        from energy_optimizer.ev_validation import build_app_validator

        validator = build_app_validator(options, config, environment["DATABASE_URL"])
        health.ev_validation_status = validator.status
    server, thread = start_dashboard_server(
        health, database_url=environment["DATABASE_URL"], port=HEALTH_PORT
    )
    LOGGER.info(
        "Read-only dashboard server ready for Home Assistant Ingress on port %s",
        HEALTH_PORT,
    )
    stop_event = threading.Event()
    coordinator = ForecastCoordinator(
        household_shadow_repository=lambda: open_bounded_context_repository(
            environment["DATABASE_URL"]
        ),
        repository_factory=lambda: open_bounded_forecast_repository(
            environment["DATABASE_URL"],
            max_runtime_seconds=options.forecast_max_runtime_seconds,
        ),
        collector_config=config,
        operations_config=ForecastOperationsConfig(
            enabled=options.forecast_operations_enabled,
            interval_minutes=options.forecast_interval_minutes,
            horizon_hours=options.forecast_horizon_hours,
            alignment_minutes=options.forecast_alignment_minutes,
            scoring_delay_minutes=options.forecast_scoring_delay_minutes,
            max_runtime_seconds=options.forecast_max_runtime_seconds,
            reserve_snapshot_enabled=options.reserve_snapshot_enabled,
            solar_headroom_enabled=options.solar_headroom_enabled,
            solar_headroom_ev_only=options.solar_headroom_ev_only,
            charging_advice_enabled=(
                options.ev_guard_enabled
                and options.solar_headroom_charger_kw == 7
                and options.shadow_max_discharge_power_w == 8500
            ),
            vehicle_target=options.vehicle_target,
            solar_headroom_charger_kw=options.solar_headroom_charger_kw,
            timezone=options.timezone,
        ),
        shadow_config=ShadowDecisionConfig(
            enabled=options.shadow_decisioning_enabled,
            allow_non_hold_recommendations=(
                options.shadow_allow_non_hold_recommendations
            ),
            decision_interval_minutes=options.shadow_decision_interval_minutes,
            max_runtime_seconds=options.shadow_decision_max_runtime_seconds,
            minimum_expected_value_aud=options.shadow_min_expected_value_aud,
            outcome_scoring_delay_minutes=(
                options.shadow_outcome_scoring_delay_minutes
            ),
            maximum_analysis_horizon_hours=(options.shadow_max_analysis_horizon_hours),
            maximum_export_power_w=options.shadow_max_export_power_w,
            maximum_discharge_power_w=options.shadow_max_discharge_power_w,
            import_limit_w=options.shadow_import_limit_w,
            discharge_efficiency=options.shadow_discharge_efficiency,
        ),
        health=health,
        ev_validator=validator,
        weather=build_weather_collector(
            options, database_url=environment["DATABASE_URL"], health=health
        ),
    )
    forecast_thread = threading.Thread(
        target=coordinator.run,
        args=(stop_event,),
        name="forecast-coordinator",
        daemon=True,
    )
    forecast_started = False
    guard = None

    def stop(_signum, _frame) -> None:
        LOGGER.info("Shutdown requested; stopping before the next collection attempt")
        stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        if options.ev_guard_enabled:
            from energy_optimizer.ev_ha_runtime import EVGuardHost

            guard = EVGuardHost(
                options=options,
                token=environment["HA_TOKEN"],
                checkpoint=Path("/data/ev-session/state.json"),
                confirmed_review=coordinator.review_confirmed_ev,
            )
            guard.start()
            health.set_headroom_consumer(guard.review, guard.charger_reading)
        elif options.ev_guard_charger_switch and options.ev_guard_notify_service:
            from energy_optimizer.ev_ha_runtime import verify_disabled_guard

            threading.Thread(
                target=verify_disabled_guard,
                args=(options, environment["HA_TOKEN"]),
                name="ev-readiness",
                daemon=True,
            ).start()
        forecast_thread.start()
        forecast_started = True
        return run_collector.main(
            stop_event=stop_event,
            score_snapshot=lambda prefix: station_reports(
                prefix, environment["HA_TOKEN"]
            ),
            on_success=health.record_success,
            on_failure=health.record_failure,
            on_context=health.record_context,
            on_headroom_power=(
                health.record_headroom_power
                if options.solar_headroom_enabled and options.ev_chart_charger_prefix
                else None
            ),
        )
    finally:
        stop_event.set()
        try:
            if guard is not None:
                health.set_headroom_consumer(None)
                guard.stop()
        finally:
            if forecast_started:
                forecast_thread.join(timeout=options.forecast_max_runtime_seconds + 5)
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            LOGGER.info("Dashboard server stopped cleanly")


if __name__ == "__main__":
    raise SystemExit(main())
