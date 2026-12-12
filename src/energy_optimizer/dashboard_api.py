"""Typed, bounded, read-only query services for the Ingress dashboard."""

from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from energy_optimizer.collection_diagnostics import collection_incidents
from energy_optimizer.db.migrations import current_revision, expected_revision
from energy_optimizer.forecast_calibration import (
    CURRENT_FORECAST_MODEL_VERSION,
    CURRENT_FORECAST_TYPE,
    CalibrationIdentity,
    ForecastCalibrationReport,
    calculate_forecast_calibration_from_rollups,
)
from energy_optimizer.forecast_retention import inspect_forecast_retention
from energy_optimizer.history_analysis import (
    calculate_gap_report,
    summarize_health_issues,
)
from energy_optimizer.persistence import ApplicationRepository, open_repository
from energy_optimizer.solar_diagnostics import calculate_solar_diagnostics
from energy_optimizer.training_provenance import (
    classify_training_cohort,
    summarize_training_provenance,
)

MAX_RANGE = timedelta(days=31)
MAX_RETURNED_POINTS = 2500
MAX_OBSERVATION_ROWS = 9000
RANGE_DURATIONS = {
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "48h": timedelta(hours=48),
    "7d": timedelta(days=7),
    "14d": timedelta(days=14),
    "30d": timedelta(days=30),
}
RESOLUTION_MINUTES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60}
OBSERVATION_COLUMNS = (
    "slot_utc",
    "observed_at_local",
    "house_consumption_w",
    "baseline_house_consumption_w",
    "pv_power_w",
    "battery_soc_percent",
    "battery_charge_power_w",
    "battery_discharge_power_w",
    "grid_import_power_w",
    "grid_export_power_w",
    "amber_import_price_per_kwh",
    "amber_export_price_per_kwh",
    "telemetry_is_healthy",
    "telemetry_health_score",
    "price_is_healthy",
    "price_health_score",
    "solar_is_healthy",
    "solar_health_score",
    "weather_is_healthy",
    "weather_health_score",
    "flow_is_healthy",
    "flow_health_score",
    "is_healthy",
    "health_score",
    "health_domains_json",
    "baseline_training_eligible",
    "baseline_exclusion_reason",
    "ev_power_w",
    "ev_source",
    "ev_charging_active",
    "ev_vehicle_soc_percent",
    "ev_vehicle_battery_power_w_raw",
    "ev_plugged_in",
    "ev_vehicle_online",
    "ev_at_home",
    "ev_telemetry_updated_at_utc",
    "ev_telemetry_age_seconds",
    "ev_telemetry_fresh",
    "ev_vehicle_status",
    "sign_convention_status",
    "sign_convention_confidence",
    "balance_residual_w",
    "temperature_c",
    "weather_condition",
)


class ApiModel(BaseModel):
    """Base contract that rejects non-JSON floating-point values."""

    model_config = ConfigDict(allow_inf_nan=False)


class WeatherArchiveResponse(ApiModel):
    collection: dict[str, Any]
    as_of: datetime
    cycles: list[dict[str, Any]]
    selected: dict[str, Any] | None = None
    attribution: str = "Weather data provided by OpenWeather, ODbL"


class ArbitrageResponse(ApiModel):
    status: str
    execution: str
    no_command_issued: bool
    reasons: list[str] = []
    items: list[dict[str, Any]] = []


class StatusResponse(ApiModel):
    app_version: str
    overall_status: str
    collector_status: str
    database_status: str
    home_assistant_status: str
    dashboard_status: Literal["healthy"] = "healthy"
    latest_successful_collection_utc: datetime | None
    latest_observation_slot_utc: datetime | None
    observation_age_seconds: float | None
    database_schema_revision: str | None
    expected_schema_revision: str
    read_only_mode: Literal[True] = True
    command_execution_enabled: Literal[False] = False
    forecast_scheduler: str = "disabled"
    last_forecast_success_utc: datetime | None = None
    forecast_age_seconds: float | None = None
    reserve_scheduler: str = "disabled"
    last_reserve_success_utc: datetime | None = None
    shadow_decisioning: str = "disabled"
    last_shadow_decision_utc: datetime | None = None
    shadow_decision_age_seconds: float | None = None
    last_shadow_decision_status: str | None = None
    shadow_outcome_scoring: str = "disabled"
    last_outcome_score_utc: datetime | None = None
    rollup_backfill_status: dict[str, Any] = Field(default_factory=dict)


class ForecastOperationStatusResponse(ApiModel):
    enabled: bool
    scheduler_status: str
    reserve_scheduler_status: str
    next_scheduled_run_utc: datetime | None
    last_attempt: dict[str, Any] | None
    last_successful_run: dict[str, Any] | None


class AccuracyMetric(ApiModel):
    sample_count: int
    total_count: int
    coverage_percent: float
    mae: float | None
    bias: float | None
    rmse: float | None


class ForecastAccuracyResponse(ApiModel):
    available: bool
    message: str | None = None
    metrics: AccuracyMetric
    by_horizon: dict[str, AccuracyMetric]
    by_local_hour: dict[str, AccuracyMetric]
    by_day_type: dict[str, AccuracyMetric]
    by_forecast_type: dict[str, AccuracyMetric]
    by_model_version: dict[str, AccuracyMetric]
    points: list[dict[str, Any]]


class ReserveHistoryResponse(ApiModel):
    available: bool
    message: str | None = None
    runs: list[dict[str, Any]] = Field(default_factory=list)


class HealthDomain(ApiModel):
    healthy: bool
    score_percent: float | None


class LiveResponse(ApiModel):
    available: bool
    slot_utc: datetime | None = None
    collected_at_utc: datetime | None = None
    battery_soc_percent: float | None = None
    battery_energy_estimate_kwh: float | None = None
    pv_power_w: float | None = None
    house_consumption_w: float | None = None
    baseline_house_consumption_w: float | None = None
    grid_power_w: float | None = None
    grid_import_power_w: float | None = None
    grid_export_power_w: float | None = None
    battery_power_w: float | None = None
    battery_charge_power_w: float | None = None
    battery_discharge_power_w: float | None = None
    amber_buy_price_aud_per_kwh: float | None = None
    amber_sell_price_aud_per_kwh: float | None = None
    battery_mode: str | None = None
    work_mode: str | None = None
    energy_balance_residual_w: float | None = None
    sign_convention_status: str | None = None
    sign_convention_confidence: str | None = None
    event_labels: list[str] = Field(default_factory=list)
    telemetry_health: HealthDomain | None = None
    price_health: HealthDomain | None = None
    solar_health: HealthDomain | None = None
    flow_health: HealthDomain | None = None
    overall_health: HealthDomain | None = None
    ev_power_w: float | None = None
    independent_ev_telemetry_available: bool = False
    ev_contamination_warning: bool = True
    ev_vehicle_configured: bool = False
    ev_vehicle_available: bool = False
    ev_vehicle_soc_percent: float | None = None
    ev_vehicle_battery_power_w_raw: float | None = None
    ev_charging_active: bool | None = None
    ev_plugged_in: bool | None = None
    ev_vehicle_online: bool | None = None
    ev_at_home: bool | None = None
    ev_telemetry_updated_at_utc: datetime | None = None
    ev_telemetry_age_seconds: float | None = None
    ev_telemetry_fresh: bool | None = None
    ev_vehicle_status: str | None = None
    ev_issues: list[str] = Field(default_factory=list)


class TimeseriesPoint(ApiModel):
    timestamp_utc: datetime
    has_observation: bool
    healthy: bool | None
    house_consumption_w: float | None
    baseline_house_consumption_w: float | None
    pv_power_w: float | None
    battery_soc_percent: float | None
    battery_charge_power_w: float | None
    battery_discharge_power_w: float | None
    grid_import_power_w: float | None
    grid_export_power_w: float | None
    amber_buy_price_aud_per_kwh: float | None
    amber_sell_price_aud_per_kwh: float | None
    ev_vehicle_soc_percent: float | None
    ev_charging_active: bool | None
    ev_plugged_in: bool | None
    sign_convention_status: str | None


class TimeseriesResponse(ApiModel):
    requested_start_utc: datetime
    requested_end_utc: datetime
    effective_start_utc: datetime | None = None
    effective_end_utc: datetime | None = None
    requested_resolution: str
    actual_resolution: str
    point_count: int
    expected_five_minute_slots: int
    collected_slots: int
    missing_slot_count: int
    coverage_percent: float
    normalized_flow_unavailable_due_to_unconfigured_signs: bool
    points: list[TimeseriesPoint]


class ForecastRunSummary(ApiModel):
    forecast_run_id: int
    created_at_utc: datetime
    forecast_type: str
    source: str
    horizon_start_utc: datetime
    horizon_end_utc: datetime
    model_version: str
    forecast_point_count: int
    actual_point_count: int
    comparison_ready: bool


class ForecastRunsResponse(ApiModel):
    runs: list[ForecastRunSummary]
    empty: bool


def _household_shadow(repository, run):
    if not run or run.get("forecast_type") != "baseline_household_load":
        return None, {}
    reader = getattr(repository, "household_shadow_read_only", None)
    try:
        packet = reader(run["id"]) if reader else None
        if packet:
            return dict(model=packet["model"], **packet["decision"]), {
                datetime.fromisoformat(start): value
                for start, _, value in packet["points"]
            }
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Shadow chart unavailable (%s)", type(exc).__name__
        )
    return None, {}


class EVChartPoint(ApiModel):
    household_shadow_w: float | None = None
    site_actual_w: float | None = None
    ev_adjustment_w: float | None = None
    ev_source: str | None = None
    ev_context: str | None = None


class ChartAdvisory(ApiModel):
    created_at_utc: datetime
    selected_action: str | None
    status: str
    selected_start_utc: datetime | None
    selected_end_utc: datetime | None
    no_command_issued: bool


class ForecastComparisonPoint(EVChartPoint):
    raw_actual_value: float | None = None
    actual_missing_reason: str | None = None
    period_start_utc: datetime
    period_end_utc: datetime
    expected_value: float
    lower_value: float | None
    upper_value: float | None
    actual_value: float | None
    error_value: float | None
    missing_actual: bool


class ForecastComparisonResponse(ApiModel):
    household_shadow: dict[str, Any] | None = None
    advisory_actions: list[ChartAdvisory] = Field(default_factory=list)
    available: bool
    message: str | None = None
    forecast_run_id: int | None = None
    forecast_type: str | None = None
    source: str | None = None
    model_version: str | None = None
    created_at_utc: datetime | None = None
    horizon_start_utc: datetime | None = None
    horizon_end_utc: datetime | None = None
    unit: str | None = None
    sample_count: int = 0
    missing_actual_count: int = 0
    excluded_actual_count: int = 0
    mae: float | None = None
    bias: float | None = None
    points: list[ForecastComparisonPoint] = Field(default_factory=list)


class ReserveResponse(ApiModel):
    available: bool
    message: str | None = None
    forecast_run_id: int | None = None
    calculation_timestamp_utc: datetime | None = None
    state_source: str | None = None
    battery_soc_percent: float | None = None
    battery_energy_estimate_kwh: float | None = None
    expected_household_demand_kwh: float | None = None
    expected_ev_demand_kwh: float | None = None
    technical_reserve_kwh: float | None = None
    emergency_reserve_kwh: float | None = None
    uncertainty_buffer_kwh: float | None = None
    gross_reserve_requirement_kwh: float | None = None
    capacity_capped_reserve_kwh: float | None = None
    unmet_reserve_requirement_kwh: float | None = None
    current_reserve_shortfall_kwh: float | None = None
    recommended_reserve_kwh: float | None = None
    potentially_tradable_energy_kwh: float | None = None
    confidence: dict[str, Any] | None = None
    readiness: bool | None = None
    opportunity_state: str | None = None
    first_candidate: dict[str, Any] | None = None
    effective_boundary: dict[str, Any] | None = None
    horizon_start_utc: datetime | None = None
    horizon_end_utc: datetime | None = None
    forecast_tier_counts: dict[str, int] = Field(default_factory=dict)
    persisted_fields: list[str] = Field(default_factory=list)
    command_issued: Literal[False] = False
    ev_vehicle_soc_percent: float | None = None
    forecast_calibration_status: str = "insufficient_data"
    calibration_warning: str | None = None
    tradable_energy_is_calibrated: bool = False
    tradable_calibration_reason: str = (
        "No independent calibration evidence is available."
    )
    linked_forecast_identity_matches_calibration: bool = False
    calibration_identity: dict[str, Any] | None = None
    calibration_wape_percent: float | None = None
    calibration_signed_energy_error_kwh: float | None = None
    cumulative_underforecast_kwh: float | None = None
    empirical_underforecast_p90_kwh: float | None = None
    empirical_underforecast_p95_kwh: float | None = None


class DataQualityResponse(ApiModel):
    incidents: dict[str, Any] = Field(default_factory=dict)
    weather_measurements_present: bool = False
    range_start_utc: datetime
    range_end_utc: datetime
    total_observations: int
    expected_five_minute_slots: int
    collected_slots: int
    missing_slots: int
    coverage_percent: float
    longest_gap_minutes: int
    longest_gap_start_utc: datetime | None
    longest_gap_end_utc: datetime | None
    first_gap: dict[str, Any] | None
    last_gap: dict[str, Any] | None
    domain_health: dict[str, dict[str, Any]]
    complete_calendar_days: int
    complete_overnight_periods: int
    eligible_baseline_rows: int
    ineligible_baseline_rows_by_reason: dict[str, int]
    materially_negative_household_demand_rows: int = 0
    forecast_tier_usage: dict[str, int]
    forecast_tier_share: dict[str, float]
    independent_ev_telemetry_available: bool
    ev_contamination_warning: bool
    ev_integration_configured: bool
    ev_telemetry_available: bool
    ev_telemetry_fresh: bool | None
    independent_ac_charger_power_available: bool
    known_charging_rows_excluded: int
    configured_grid_power_sign: str
    configured_battery_power_sign: str
    configured_sign_confidence: str
    configured_sign_supporting_samples: int
    configured_balance_tolerance_w: float
    sign_convention_confidence: dict[str, int]
    average_absolute_balance_residual_w: float | None
    residual_median_w: float | None = None
    residual_p95_w: float | None = None
    residual_max_w: float | None = None
    rows_above_tolerance: int = 0
    latest_anomaly: dict[str, Any] | None = None
    top_recent_anomalies: list[dict[str, Any]] = Field(default_factory=list)
    weather_features: str = "unavailable"
    temperature_model_adjustment: str = "disabled_not_implemented"
    training_policy: str = "legacy_all_eligible"
    training_cohort_counts: dict[str, int] = Field(default_factory=dict)
    verified_share: float = 0
    unverified_share: float = 0
    contamination_reason: str | None = None
    first_verified_ev_telemetry_utc: datetime | None = None
    exact_slots_currently_qualified: int = 0
    exact_slots_total: int = 2016
    exact_slot_coverage_percent: float = 0
    historic_missing_slots: int = 0
    current_24h_coverage_percent: float = 0
    current_collection_healthy: bool = False


class ForecastStorageResponse(ApiModel):
    point_retention_days: int
    run_retention_days: int
    retention_enabled: bool
    tables: list[dict[str, Any]]
    latest_retention_run: dict[str, Any] | None
    latest_rollup_date: Any | None
    retention_health: str
    retention_diagnostics: dict[str, Any]
    database_size_bytes: int | None = None


class SolarDiagnosticsResponse(ApiModel):
    range_start_utc: datetime
    range_end_utc: datetime
    requested_range: str
    truncated: bool
    automatic_derating_applied: Literal[False] = False
    curtailment_proven: Literal[False] = False
    days: list[dict[str, Any]] = Field(default_factory=list)


class ForecastComparisonCardPoint(EVChartPoint):
    period_start_utc: datetime
    period_end_utc: datetime
    forecast_w: float
    lower_w: float | None = None
    upper_w: float | None = None
    actual_w: float | None = None
    actual_eligible: bool
    actual_missing_reason: str | None = None
    future: bool
    actual_source: str | None = None
    exclusion_reason: str | None = None


class ForecastComparisonCardResponse(ApiModel):
    household_shadow: dict[str, Any] | None = None
    advisory_actions: list[ChartAdvisory] = Field(default_factory=list)
    mode: Literal["live", "latest_complete"]
    run_id: int | None = None
    created_at_utc: datetime | None = None
    period_start_utc: datetime | None = None
    period_end_utc: datetime | None = None
    identity: dict[str, Any] = Field(default_factory=dict)
    points: list[ForecastComparisonCardPoint] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    coverage: dict[str, Any] = Field(default_factory=dict)
    calibration_status: str = "insufficient_data"
    now_utc: datetime
    uncertainty_status: str = "not_available_for_model"
    empty_state: dict[str, str] | None = None


class ShadowDecisionResponse(ApiModel):
    available: bool
    message: str | None = None
    decision: dict[str, Any] | None = None
    solar_headroom_review: dict[str, Any] | None = None


class ShadowDecisionListResponse(ApiModel):
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    empty: bool = True


class ShadowOutcomeListResponse(ApiModel):
    outcomes: list[dict[str, Any]] = Field(default_factory=list)
    empty: bool = True


class DashboardQueryError(ValueError):
    """Stable client-safe query validation failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class DashboardService:
    """Open short-lived repositories and expose only bounded presentation queries."""

    def __init__(
        self, database_url: str, health: Any, repository_factory=open_repository
    ):
        self.database_url = database_url
        self.health = health
        self.repository_factory = repository_factory

    @contextmanager
    def _repository(self):
        repository: ApplicationRepository = self.repository_factory(self.database_url)
        try:
            yield repository
        finally:
            repository.close()

    def arbitrage(self) -> ApiModel:
        from energy_optimizer.arbitrage.opportunity import board

        with self._repository() as repository:
            body = board(repository, now=datetime.now(UTC))
        return ArbitrageResponse(**body)

    def weather_archive(
        self,
        *,
        cycle_id: str | None = None,
        as_of: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> ApiModel:
        from uuid import UUID

        from energy_optimizer.weather.repository import WeatherRepository

        current = datetime.now(UTC)
        cutoff = as_of or current
        if cutoff.tzinfo is None or cutoff.utcoffset() is None or cutoff > current:
            raise DashboardQueryError(
                "invalid_weather_time", "Weather as-of must be an aware past timestamp."
            )
        if cycle_id is not None:
            try:
                UUID(cycle_id)
            except ValueError:
                raise DashboardQueryError(
                    "invalid_cycle", "Invalid weather cycle identity."
                ) from None
        if not 1 <= limit <= 200 or not 0 <= offset <= 1000:
            raise DashboardQueryError(
                "weather_query_bound", "Weather query exceeds bounds."
            )
        with self._repository() as repository:
            archive = WeatherRepository(repository)
            history = archive.history(as_of=cutoff, limit=100)
            selected = cycle_id or (history[0]["id"] if history else None)
            cycle = (
                archive.cycle(
                    cycle_id=selected, as_of=cutoff, limit=limit, offset=offset
                )
                if selected
                else None
            )
        _, health = self.health.response()
        return WeatherArchiveResponse(
            collection=(
                {"status": "historical_query"}
                if as_of is not None
                else health.get("weather_collection", {"status": "disabled"})
            ),
            as_of=cutoff,
            cycles=history,
            selected=cycle,
        )

    def status(self) -> StatusResponse:
        _, health = self.health.response()
        revision = None
        latest = None
        database_status = str(health["database"])
        try:
            with self._repository() as repository:
                repository.ping()
                revision = current_revision(repository.engine)
                latest = repository.latest_observation_read_only()
        except Exception:
            database_status = "unhealthy"
        healthy = (
            health["collector"] == "healthy"
            and database_status == "healthy"
            and health["home_assistant"] == "healthy"
        )
        latest_slot = health["last_slot_utc"]
        latest_collection = health["last_successful_collection_utc"]
        observation_age = health["observation_age_seconds"]
        if latest is not None:
            latest_slot = latest_slot or _utc(latest["slot_utc"])
            latest_collection = latest_collection or _utc(latest["observed_at_utc"])
            if observation_age is None:
                observation_age = max(
                    (datetime.now(UTC) - _utc(latest["slot_utc"])).total_seconds(), 0
                )
        return StatusResponse(
            app_version=str(health["version"]),
            overall_status="healthy" if healthy else "unhealthy",
            collector_status=str(health["collector"]),
            database_status=database_status,
            home_assistant_status=str(health["home_assistant"]),
            latest_successful_collection_utc=latest_collection,
            latest_observation_slot_utc=latest_slot,
            observation_age_seconds=observation_age,
            database_schema_revision=revision,
            expected_schema_revision=expected_revision(),
            forecast_scheduler=str(health.get("forecast_scheduler", "disabled")),
            last_forecast_success_utc=health.get("last_forecast_success_utc"),
            forecast_age_seconds=_number(health.get("forecast_age_seconds")),
            reserve_scheduler=str(health.get("reserve_scheduler", "disabled")),
            last_reserve_success_utc=health.get("last_reserve_success_utc"),
            shadow_decisioning=str(health.get("shadow_decisioning", "disabled")),
            last_shadow_decision_utc=health.get("last_shadow_decision_utc"),
            shadow_decision_age_seconds=_number(
                health.get("shadow_decision_age_seconds")
            ),
            last_shadow_decision_status=health.get("last_shadow_decision_status"),
            shadow_outcome_scoring=str(
                health.get("shadow_outcome_scoring", "disabled")
            ),
            last_outcome_score_utc=health.get("last_outcome_score_utc"),
            rollup_backfill_status=dict(health.get("rollup_backfill_status") or {}),
        )

    def forecast_operations_status(self) -> ForecastOperationStatusResponse:
        _, health = self.health.response()
        with self._repository() as repository:
            status = repository.forecast_operations_status_read_only()
        return ForecastOperationStatusResponse(
            enabled=health.get("forecast_scheduler") != "disabled",
            scheduler_status=str(health.get("forecast_scheduler", "disabled")),
            reserve_scheduler_status=str(health.get("reserve_scheduler", "disabled")),
            next_scheduled_run_utc=health.get("next_forecast_run_utc"),
            last_attempt=_attempt_json(status["last_attempt"]),
            last_successful_run=_attempt_json(status["last_success"]),
        )

    def forecast_accuracy(
        self,
        *,
        range_name: str = "7d",
        forecast_run_id: int | None = None,
        now: datetime | None = None,
    ) -> ForecastAccuracyResponse:
        start, end = resolve_window(
            range_name=range_name, start=None, end=None, now=now
        )
        with self._repository() as repository:
            rows = repository.forecast_accuracy_rows_read_only(
                after=start,
                before=end,
                forecast_run_id=forecast_run_id,
            )
        groups: dict[str, dict[str, list[dict[str, Any]]]] = {
            "horizon": defaultdict(list),
            "hour": defaultdict(list),
            "day_type": defaultdict(list),
            "forecast_type": defaultdict(list),
            "model": defaultdict(list),
        }
        points = []
        for row in rows:
            period = _utc(row["period_start_utc"])
            created = _utc(row["created_at_utc"])
            horizon_hours = max((period - created).total_seconds() / 3600, 0)
            horizon = (
                "0-6h"
                if horizon_hours < 6
                else (
                    "6-12h"
                    if horizon_hours < 12
                    else "12-24h" if horizon_hours < 24 else "24h+"
                )
            )
            local = period.astimezone(ZoneInfo("Australia/Brisbane"))
            metadata = row.get("metadata_json") or {}
            local_hour = int(metadata.get("local_hour", local.hour))
            day_type = str(
                metadata.get(
                    "day_type", "weekend" if local.weekday() >= 5 else "weekday"
                )
            )
            groups["horizon"][horizon].append(row)
            groups["hour"][f"{local_hour:02d}"].append(row)
            groups["day_type"][day_type].append(row)
            groups["forecast_type"][str(row["forecast_type"])].append(row)
            groups["model"][str(row["model_version"])].append(row)
            points.append(
                {
                    "forecast_run_id": row["forecast_run_id"],
                    "period_start_utc": period.isoformat(),
                    "expected_value": row["expected_value"],
                    "actual_value": row["actual_value"],
                    "absolute_error": row["absolute_error"],
                    "signed_error": row["signed_error"],
                    "health_eligible": row["health_eligible"],
                    "missing_reason": row["missing_reason"],
                    "model_version": row["model_version"],
                }
            )
        empty_metric = _accuracy_metric([])
        return ForecastAccuracyResponse(
            available=bool(rows),
            message=None if rows else "No scheduled forecast scores are available.",
            metrics=_accuracy_metric(rows) if rows else empty_metric,
            by_horizon={
                key: _accuracy_metric(value) for key, value in groups["horizon"].items()
            },
            by_local_hour={
                key: _accuracy_metric(value) for key, value in groups["hour"].items()
            },
            by_day_type={
                key: _accuracy_metric(value)
                for key, value in groups["day_type"].items()
            },
            by_forecast_type={
                key: _accuracy_metric(value)
                for key, value in groups["forecast_type"].items()
            },
            by_model_version={
                key: _accuracy_metric(value) for key, value in groups["model"].items()
            },
            points=points,
        )

    def forecast_calibration(
        self, *, range_name: str = "30d", now: datetime | None = None
    ) -> ForecastCalibrationReport:
        start, end = resolve_window(
            range_name=range_name, start=None, end=None, now=now
        )
        with self._repository() as repository:
            zone = ZoneInfo(str(getattr(self.health, "timezone", "Australia/Brisbane")))
            rows, truncated = repository.forecast_rollup_rows_read_only(
                after_date=start.astimezone(zone).date(),
                before_date=end.astimezone(zone).date() + timedelta(days=1),
            )
        report = calculate_forecast_calibration_from_rollups(
            rows,
            current_identity=self._current_calibration_identity(),
            minimum_complete_dates=int(
                getattr(self.health, "calibration_min_complete_days", 7)
            ),
            complete_day_coverage_percent=float(
                getattr(self.health, "calibration_complete_day_coverage_percent", 95)
            ),
            minimum_weekday_dates=int(
                getattr(self.health, "calibration_min_weekday_days", 5)
            ),
            minimum_weekend_dates=int(
                getattr(self.health, "calibration_min_weekend_days", 1)
            ),
            requested_start=start,
            requested_end=end,
            truncated=truncated,
        )
        self.health.calibration_status = report.status
        return report

    def _current_calibration_identity(self) -> CalibrationIdentity:
        return CalibrationIdentity(
            forecast_type=CURRENT_FORECAST_TYPE,
            model_version=CURRENT_FORECAST_MODEL_VERSION,
            alignment_version="full_5m_v1",
            training_policy=str(
                getattr(self.health, "demand_training_policy", "verified_preferred")
            ),
        )

    def forecast_storage(self) -> ForecastStorageResponse:
        point_days = int(getattr(self.health, "forecast_point_retention_days", 90))
        run_days = int(getattr(self.health, "forecast_run_retention_days", 365))
        enabled = bool(getattr(self.health, "retention_enabled", False))
        with self._repository() as repository:
            report = inspect_forecast_retention(
                repository,
                now=datetime.now(UTC),
                point_retention_days=point_days,
            )
        latest = report["latest_retention_run"]
        diagnostics = report["retention_diagnostics"]
        health = _retention_health(enabled, latest, diagnostics)
        return ForecastStorageResponse(
            point_retention_days=point_days,
            run_retention_days=run_days,
            retention_enabled=enabled,
            tables=report["tables"],
            latest_retention_run=latest,
            latest_rollup_date=report["latest_rollup_date"],
            retention_health=health,
            retention_diagnostics=diagnostics,
            database_size_bytes=report["database_size_bytes"],
        )

    def solar_forecast_diagnostics(
        self, *, range_name: str = "30d", now: datetime | None = None
    ) -> SolarDiagnosticsResponse:
        start, end = resolve_window(
            range_name=range_name, start=None, end=None, now=now
        )
        with self._repository() as repository:
            rows, truncated = repository.solar_diagnostic_rows_read_only(
                after=start, before=end
            )
        response = SolarDiagnosticsResponse(
            range_start_utc=start,
            range_end_utc=end,
            requested_range=range_name,
            truncated=truncated,
            days=calculate_solar_diagnostics(rows, now=now or datetime.now(UTC)),
        )
        self.health.solar_diagnostics = (
            "warning" if truncated else ("available" if response.days else "optional")
        )
        return response

    def reserve_history(
        self, *, range_name: str = "30d", now: datetime | None = None
    ) -> ReserveHistoryResponse:
        start, end = resolve_window(
            range_name=range_name, start=None, end=None, now=now
        )
        with self._repository() as repository:
            rows = repository.reserve_history_read_only(after=start, before=end)
        runs = [
            {
                "reserve_run_id": row["id"],
                "forecast_run_id": row["forecast_run_id"],
                "evaluation_timestamp_utc": _utc(
                    row["evaluation_timestamp_utc"]
                ).isoformat(),
                "recommended_reserve_kwh": row["recommended_reserve_kwh"],
                "gross_reserve_requirement_kwh": row["gross_reserve_requirement_kwh"],
                "battery_energy_kwh": row["battery_energy_kwh"],
                "expected_demand_kwh": row["household_demand_kwh"],
                "uncertainty_buffer_kwh": row["uncertainty_buffer_kwh"],
                "potentially_tradable_kwh": row["potentially_tradable_kwh"],
                "confidence": row["confidence"],
                "confidence_score": row["confidence_score"],
                "effective_boundary": row["effective_boundary_json"],
                "readiness": row["ready_for_manual_review"],
                "command_issued": False,
            }
            for row in rows
        ]
        return ReserveHistoryResponse(
            available=bool(runs),
            message=(
                None if runs else "No complete reserve audit snapshots are available."
            ),
            runs=runs,
        )

    def live(self) -> LiveResponse:
        with self._repository() as repository:
            row = repository.latest_observation_read_only()
        if row is None:
            return LiveResponse(available=False)
        direct_ev = (
            row.get("ev_source") == "charger" and row.get("ev_power_w") is not None
        )
        domains = row.get("health_domains_json") or {}
        ev_health = domains.get("ev", {}) if isinstance(domains, dict) else {}
        return LiveResponse(
            available=True,
            slot_utc=_utc(row.get("slot_utc")),
            collected_at_utc=_utc(row.get("observed_at_utc")),
            battery_soc_percent=_number(row.get("battery_soc_percent")),
            battery_energy_estimate_kwh=_number(row.get("battery_energy_estimate_kwh")),
            pv_power_w=_number(row.get("pv_power_w")),
            house_consumption_w=_number(row.get("house_consumption_w")),
            baseline_house_consumption_w=_number(
                row.get("baseline_house_consumption_w")
            ),
            grid_power_w=_number(row.get("grid_power_w")),
            grid_import_power_w=_number(row.get("grid_import_power_w")),
            grid_export_power_w=_number(row.get("grid_export_power_w")),
            battery_power_w=_number(row.get("battery_power_w")),
            battery_charge_power_w=_number(row.get("battery_charge_power_w")),
            battery_discharge_power_w=_number(row.get("battery_discharge_power_w")),
            amber_buy_price_aud_per_kwh=_number(row.get("amber_import_price_per_kwh")),
            amber_sell_price_aud_per_kwh=_number(row.get("amber_export_price_per_kwh")),
            battery_mode=row.get("battery_mode"),
            work_mode=row.get("work_mode"),
            energy_balance_residual_w=_number(row.get("balance_residual_w")),
            sign_convention_status=row.get("sign_convention_status"),
            sign_convention_confidence=row.get("sign_convention_confidence"),
            event_labels=[str(value) for value in (row.get("event_labels_json") or [])],
            telemetry_health=_domain(row, "telemetry"),
            price_health=_domain(row, "price"),
            solar_health=_domain(row, "solar"),
            flow_health=_domain(row, "flow"),
            overall_health=HealthDomain(
                healthy=bool(row.get("is_healthy")),
                score_percent=_number(row.get("health_score")),
            ),
            ev_power_w=_number(row.get("ev_power_w")) if direct_ev else None,
            independent_ev_telemetry_available=direct_ev,
            ev_contamination_warning=not direct_ev,
            ev_vehicle_configured=bool(
                ev_health.get("configured")
                or row.get("ev_source") == "byd_vehicle_cloud"
            ),
            ev_vehicle_available=bool(ev_health.get("available")),
            ev_vehicle_soc_percent=_number(row.get("ev_vehicle_soc_percent")),
            ev_vehicle_battery_power_w_raw=_number(
                row.get("ev_vehicle_battery_power_w_raw")
            ),
            ev_charging_active=row.get("ev_charging_active"),
            ev_plugged_in=row.get("ev_plugged_in"),
            ev_vehicle_online=row.get("ev_vehicle_online"),
            ev_at_home=row.get("ev_at_home"),
            ev_telemetry_updated_at_utc=_optional_utc(
                row.get("ev_telemetry_updated_at_utc")
            ),
            ev_telemetry_age_seconds=_number(row.get("ev_telemetry_age_seconds")),
            ev_telemetry_fresh=row.get("ev_telemetry_fresh"),
            ev_vehicle_status=row.get("ev_vehicle_status"),
            ev_issues=[
                str(issue.get("code"))
                for issue in ev_health.get("issues", [])
                if isinstance(issue, dict) and issue.get("code")
            ],
        )

    def timeseries(
        self,
        *,
        range_name: str = "24h",
        start: datetime | None = None,
        end: datetime | None = None,
        resolution: str = "auto",
        now: datetime | None = None,
    ) -> TimeseriesResponse:
        start_utc, end_utc = resolve_window(
            range_name=range_name, start=start, end=end, now=now
        )
        requested_start, requested_end = start_utc, end_utc
        start_utc, end_utc = observation_window(
            start_utc, end_utc, preset=start is None, range_name=range_name
        )
        actual_resolution = resolve_resolution(start_utc, end_utc, resolution)
        with self._repository() as repository:
            rows = repository.dashboard_observation_rows_read_only(
                start=start_utc,
                end=end_utc,
                columns=OBSERVATION_COLUMNS,
                limit=MAX_OBSERVATION_ROWS,
            )
        gap = calculate_gap_report(
            [_utc(row["slot_utc"]) for row in rows], start=start_utc, end=end_utc
        )
        points = aggregate_timeseries(
            rows, start=start_utc, end=end_utc, resolution=actual_resolution
        )
        directional_columns = (
            "grid_import_power_w",
            "grid_export_power_w",
            "battery_charge_power_w",
            "battery_discharge_power_w",
        )
        unconfigured_normalized_flow = bool(rows) and all(
            all(row.get(name) is None for name in directional_columns)
            and row.get("sign_convention_status") == "unconfirmed"
            for row in rows
        )
        return TimeseriesResponse(
            requested_start_utc=requested_start,
            requested_end_utc=requested_end,
            effective_start_utc=start_utc,
            effective_end_utc=end_utc,
            requested_resolution=resolution,
            actual_resolution=actual_resolution,
            point_count=len(points),
            expected_five_minute_slots=gap["expected_slots"],
            collected_slots=gap["collected_slots"],
            missing_slot_count=gap["missing_slots"],
            coverage_percent=gap["coverage_percent"],
            normalized_flow_unavailable_due_to_unconfigured_signs=(
                unconfigured_normalized_flow
            ),
            points=points,
        )

    def forecast_runs(
        self,
        *,
        forecast_type: str | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        limit: int = 25,
    ) -> ForecastRunsResponse:
        with self._repository() as repository:
            rows = repository.forecast_run_summaries_read_only(
                forecast_type=forecast_type,
                after=after,
                before=before,
                limit=limit,
            )
        runs = [
            ForecastRunSummary(
                forecast_run_id=row["id"],
                created_at_utc=_utc(row["created_at_utc"]),
                forecast_type=row["forecast_type"],
                source=row["source"],
                horizon_start_utc=_utc(row["horizon_start_utc"]),
                horizon_end_utc=_utc(row["horizon_end_utc"]),
                model_version=row["model_version"],
                forecast_point_count=row["point_count"],
                actual_point_count=row["actual_point_count"],
                comparison_ready=row["point_count"] > 0,
            )
            for row in rows
        ]
        return ForecastRunsResponse(runs=runs, empty=not runs)

    def forecast_comparison(
        self,
        *,
        forecast_run_id: int | None = None,
        forecast_type: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = MAX_RETURNED_POINTS,
    ) -> ForecastComparisonResponse:
        with self._repository() as repository:
            run = repository.forecast_comparison_read_only(
                forecast_run_id=forecast_run_id,
                forecast_type=forecast_type,
                start=start,
                end=end,
                limit=limit,
            )
            shadow, shadow_points = _household_shadow(repository, run)
        if run is None or not run["points"]:
            return ForecastComparisonResponse(
                available=False,
                message="No persisted forecast series is available for this period.",
                forecast_run_id=forecast_run_id,
                forecast_type=forecast_type,
            )
        points = []
        errors = []
        for row in run["points"]:
            error = _number(row.get("error_value"))
            if error is not None:
                errors.append(error)
            actual = _number(row.get("actual_value"))
            points.append(
                ForecastComparisonPoint(
                    household_shadow_w=shadow_points.get(_utc(row["period_start_utc"])),
                    period_start_utc=_utc(row["period_start_utc"]),
                    period_end_utc=_utc(row["period_end_utc"]),
                    expected_value=float(row["expected_value"]),
                    lower_value=_number(row.get("lower_value")),
                    upper_value=_number(row.get("upper_value")),
                    actual_value=actual,
                    site_actual_w=row.get("site_actual_w"),
                    ev_adjustment_w=row.get("ev_adjustment_w"),
                    ev_source=row.get("ev_source"),
                    ev_context=row.get("ev_context"),
                    raw_actual_value=_number(row.get("raw_actual_value")),
                    actual_missing_reason=row.get("actual_missing_reason"),
                    error_value=error,
                    missing_actual=actual is None,
                )
            )
        return ForecastComparisonResponse(
            available=True,
            household_shadow=shadow,
            forecast_run_id=run["id"],
            forecast_type=run["forecast_type"],
            source=run["source"],
            model_version=run["model_version"],
            created_at_utc=_utc(run["created_at_utc"]),
            horizon_start_utc=_utc(run["horizon_start_utc"]),
            horizon_end_utc=_utc(run["horizon_end_utc"]),
            unit=run["points"][0]["unit"],
            advisory_actions=run.get("advisory_actions", []),
            sample_count=len(errors),
            missing_actual_count=len(points) - len(errors),
            excluded_actual_count=sum(
                p.actual_value is None and p.raw_actual_value is not None
                for p in points
            ),
            mae=sum(abs(value) for value in errors) / len(errors) if errors else None,
            bias=sum(errors) / len(errors) if errors else None,
            points=points,
        )

    def forecast_comparison_card(
        self, *, mode: str = "live", now: datetime | None = None
    ) -> ForecastComparisonCardResponse:
        if mode not in {"live", "latest_complete"}:
            raise DashboardQueryError(
                "invalid_mode", "Mode must be live or latest_complete."
            )
        current = (now or datetime.now(UTC)).astimezone(UTC)
        identity = self._current_calibration_identity()
        with self._repository() as repository:
            run = repository.forecast_comparison_card_read_only(
                mode=mode,
                now=current,
                forecast_type=identity.forecast_type,
                model_version=identity.model_version,
                alignment_version=identity.alignment_version,
                training_policy=identity.training_policy,
                complete_coverage_percent=float(
                    getattr(
                        self.health,
                        "calibration_complete_day_coverage_percent",
                        95,
                    )
                ),
            )
            shadow, shadow_points = _household_shadow(repository, run)
        if run is None:
            code = "no_current_forecast" if mode == "live" else "no_complete_forecast"
            message = (
                "No current-model live forecast is available."
                if mode == "live"
                else (
                    "No complete current-model forecast has matured yet. "
                    "The live forecast may still be available."
                )
            )
            return ForecastComparisonCardResponse(
                mode=mode,
                identity=identity.model_dump(),
                now_utc=current,
                calibration_status=str(
                    getattr(self.health, "calibration_status", "insufficient_data")
                ),
                empty_state={"code": code, "message": message},
            )
        points: list[ForecastComparisonCardPoint] = []
        compared: list[tuple[float, float, float]] = []
        matured_count = 0
        pending_count = 0
        observed_pending_count = 0
        scored_count = 0
        for row in run["points"][:288]:
            start = _utc(row["period_start_utc"])
            end = _utc(row["period_end_utc"])
            future = end > current
            if not future:
                matured_count += 1
            source = row.get("actual_source")
            if not future:
                pending_count += int(source == "observations_pending_score")
                scored_count += int(source == "stored_score")
            actual = _number(row.get("actual_value"))
            eligible = bool(
                not future and row.get("health_eligible") is True and actual is not None
            )
            if eligible and source == "observations_pending_score":
                observed_pending_count += 1
            reason = None
            if future:
                actual = None
                reason = "future_interval"
            elif not eligible:
                actual = None
                reason = str(row.get("missing_reason") or "not_scored_or_ineligible")
            expected = float(row["expected_value"])
            if eligible and actual is not None:
                compared.append(
                    (expected, actual, max((end - start).total_seconds() / 3600, 0))
                )
            points.append(
                ForecastComparisonCardPoint(
                    household_shadow_w=shadow_points.get(start),
                    period_start_utc=start,
                    period_end_utc=end,
                    forecast_w=expected,
                    lower_w=_number(row.get("lower_value")),
                    upper_w=_number(row.get("upper_value")),
                    actual_w=actual,
                    site_actual_w=None if future else row.get("site_actual_w"),
                    ev_adjustment_w=None if future else row.get("ev_adjustment_w"),
                    ev_source=None if future else row.get("ev_source"),
                    ev_context=None if future else row.get("ev_context"),
                    actual_eligible=eligible,
                    actual_missing_reason=reason,
                    future=future,
                    actual_source=None if future else source,
                    exclusion_reason=row.get("exclusion_reason"),
                )
            )
        errors = [actual - expected for expected, actual, _ in compared]
        forecast_energy = sum(
            expected * hours / 1000 for expected, _, hours in compared
        )
        actual_energy = sum(actual * hours / 1000 for _, actual, hours in compared)
        absolute_error_sum = sum(abs(value) for value in errors)
        total_points = len(points)
        eligible_count = len(compared)
        return ForecastComparisonCardResponse(
            mode=mode,
            run_id=int(run["id"]),
            household_shadow=shadow,
            advisory_actions=run.get("advisory_actions", []),
            created_at_utc=_utc(run["created_at_utc"]),
            period_start_utc=_utc(run["horizon_start_utc"]),
            period_end_utc=_utc(run["horizon_end_utc"]),
            identity={
                "forecast_type": run["forecast_type"],
                "model_version": run["model_version"],
                "alignment_version": (run.get("metadata_json") or {}).get(
                    "alignment_version"
                ),
                "training_policy": (run.get("metadata_json") or {}).get(
                    "training_policy"
                ),
            },
            points=points,
            uncertainty_status=(
                "stored_bounds"
                if any(p.lower_w is not None and p.upper_w is not None for p in points)
                else "not_available_for_model"
            ),
            metrics={
                "period_label": (
                    "Compared elapsed period"
                    if mode == "live"
                    else "Compared eligible intervals of completed forecast"
                ),
                "forecast_energy_kwh": forecast_energy if compared else None,
                "actual_energy_kwh": actual_energy if compared else None,
                "signed_energy_error_kwh": (
                    actual_energy - forecast_energy if compared else None
                ),
                "signed_error_convention": "actual_minus_forecast",
                "mae_w": (
                    absolute_error_sum / eligible_count if eligible_count else None
                ),
                "bias_w": sum(errors) / eligible_count if eligible_count else None,
                "wape_percent": (
                    absolute_error_sum
                    / sum(abs(actual) for _, actual, _ in compared)
                    * 100
                    if compared and sum(abs(actual) for _, actual, _ in compared) > 0
                    else None
                ),
            },
            coverage={
                "total_intervals": total_points,
                "matured_intervals": matured_count,
                "officially_scored_intervals": scored_count,
                "observed_pending_score_intervals": observed_pending_count,
                "pending_official_score_intervals": pending_count,
                "eligible_actual_intervals": eligible_count,
                "elapsed_proportion_percent": (
                    matured_count / total_points * 100 if total_points else 0
                ),
                "matured_actual_coverage_percent": (
                    eligible_count / matured_count * 100 if matured_count else 0
                ),
            },
            calibration_status=str(
                getattr(self.health, "calibration_status", "insufficient_data")
            ),
            now_utc=current,
        )

    def latest_shadow_decision(self) -> ShadowDecisionResponse:
        with self._repository() as repository:
            rows = repository.shadow_decision_rows_read_only(limit=1)
            detail = (
                repository.shadow_decision_detail_read_only(int(rows[0]["id"]))
                if rows
                else None
            )
        if detail is None:
            disabled = (
                getattr(self.health, "shadow_decisioning", "disabled") == "disabled"
            )
            return ShadowDecisionResponse(
                available=False,
                message=(
                    "Shadow decisioning is disabled. Collection, forecasting "
                    "and reserve calculations remain active."
                    if disabled
                    else (
                        "Shadow decisioning is enabled but no auditable decision "
                        "is available yet."
                    )
                ),
            )
        review = getattr(self.health, "latest_headroom_review", None)
        return ShadowDecisionResponse(
            available=True,
            decision=detail,
            solar_headroom_review=(
                review(int(detail["id"]), now=datetime.now(UTC)) if review else None
            ),
        )

    def shadow_decisions(self, *, limit: int = 50) -> ShadowDecisionListResponse:
        with self._repository() as repository:
            rows = repository.shadow_decision_rows_read_only(limit=limit)
        return ShadowDecisionListResponse(decisions=rows, empty=not rows)

    def shadow_decision(self, decision_run_id: int) -> ShadowDecisionResponse:
        with self._repository() as repository:
            row = repository.shadow_decision_detail_read_only(decision_run_id)
        return ShadowDecisionResponse(
            available=row is not None,
            message=None if row is not None else "Shadow decision was not found.",
            decision=row,
        )

    def shadow_outcomes(self, *, limit: int = 100) -> ShadowOutcomeListResponse:
        with self._repository() as repository:
            rows = repository.shadow_outcome_rows_read_only(limit=limit)
        return ShadowOutcomeListResponse(outcomes=rows, empty=not rows)

    def reserve_latest(self) -> ReserveResponse:
        calibration = ForecastCalibrationReport(
            status="insufficient_data",
            status_reason="Aligned out-of-sample calibration is not yet sufficient.",
            metrics={"total_points": 0, "eligible_points": 0, "coverage": 0},
            metrics_by_horizon={},
            metrics_by_local_hour={},
            current_identity=self._current_calibration_identity(),
        )
        linked_identity_matches = False
        with self._repository() as repository:
            audit = repository.latest_reserve_audit_read_only()
            run = repository.latest_reserve_run_read_only()
            latest = repository.latest_observation_read_only()
            if hasattr(repository, "forecast_rollup_rows_read_only"):
                current = datetime.now(UTC)
                start = current - timedelta(
                    days=int(getattr(self.health, "calibration_window_days", 30))
                )
                zone = ZoneInfo(
                    str(getattr(self.health, "timezone", "Australia/Brisbane"))
                )
                rollups, truncated = repository.forecast_rollup_rows_read_only(
                    after_date=start.astimezone(zone).date(),
                    before_date=current.astimezone(zone).date() + timedelta(days=1),
                )
                calibration = calculate_forecast_calibration_from_rollups(
                    rollups,
                    current_identity=self._current_calibration_identity(),
                    minimum_complete_dates=int(
                        getattr(self.health, "calibration_min_complete_days", 7)
                    ),
                    complete_day_coverage_percent=float(
                        getattr(
                            self.health, "calibration_complete_day_coverage_percent", 95
                        )
                    ),
                    minimum_weekday_dates=int(
                        getattr(self.health, "calibration_min_weekday_days", 5)
                    ),
                    minimum_weekend_dates=int(
                        getattr(self.health, "calibration_min_weekend_days", 1)
                    ),
                    requested_start=start,
                    requested_end=current,
                    truncated=truncated,
                )
            if audit is not None:
                linked_run = repository.forecast_run(int(audit["forecast_run_id"]))
                if linked_run is not None:
                    metadata = linked_run.get("metadata_json") or {}
                    linked_identity_matches = (
                        linked_run.get("forecast_type")
                        == calibration.current_identity.forecast_type
                        and linked_run.get("model_version")
                        == calibration.current_identity.model_version
                        and metadata.get("alignment_version")
                        == calibration.current_identity.alignment_version
                        and metadata.get("training_policy")
                        == calibration.current_identity.training_policy
                    )
        tradable_calibrated = (
            calibration.status in {"acceptable", "good"}
            and calibration.independent_evidence_sufficient
            and calibration.required_horizons_present
            and not calibration.quality_blocks
            and linked_identity_matches
        )
        if audit is None:
            tradable_reason = (
                "No complete reserve audit is linked to a scheduled forecast run."
            )
        elif not linked_identity_matches:
            tradable_reason = (
                "The reserve run's linked forecast identity does not match the "
                "current calibration identity."
            )
        elif calibration.quality_blocks:
            tradable_reason = (
                "Calibration evidence is blocked: "
                + ", ".join(calibration.quality_blocks)
                + "."
            )
        elif not calibration.independent_evidence_sufficient:
            tradable_reason = (
                "Independent target-slot/date evidence has not reached the "
                "configured threshold."
            )
        elif calibration.status not in {"acceptable", "good"}:
            tradable_reason = (
                f"Independent calibration status is {calibration.status}, not "
                "acceptable or good."
            )
        else:
            tradable_reason = (
                "The linked forecast identity has sufficient acceptable independent "
                "calibration evidence."
            )
        calibration_warning = None if tradable_calibrated else tradable_reason
        self.health.calibration_status = calibration.status
        self.health.reserve_empirical_confidence = (
            "available"
            if calibration.p95_cumulative_underforecast_kwh is not None
            else "unavailable"
        )
        if audit is not None:
            confidence_json = audit.get("confidence_json") or {}
            return ReserveResponse(
                available=True,
                forecast_run_id=audit["forecast_run_id"],
                calculation_timestamp_utc=_utc(audit["evaluation_timestamp_utc"]),
                state_source=audit["observation_source"],
                battery_soc_percent=_number(audit["battery_soc_percent"]),
                battery_energy_estimate_kwh=_number(audit["battery_energy_kwh"]),
                expected_household_demand_kwh=_number(audit["household_demand_kwh"]),
                expected_ev_demand_kwh=_number(audit["ev_demand_kwh"]),
                technical_reserve_kwh=_number(audit["technical_reserve_kwh"]),
                emergency_reserve_kwh=_number(audit["emergency_reserve_kwh"]),
                uncertainty_buffer_kwh=_number(audit["uncertainty_buffer_kwh"]),
                gross_reserve_requirement_kwh=_number(
                    audit["gross_reserve_requirement_kwh"]
                ),
                capacity_capped_reserve_kwh=_number(
                    audit["capacity_capped_reserve_kwh"]
                ),
                unmet_reserve_requirement_kwh=_number(
                    audit["unmet_reserve_requirement_kwh"]
                ),
                current_reserve_shortfall_kwh=_number(
                    audit["current_reserve_shortfall_kwh"]
                ),
                recommended_reserve_kwh=_number(audit["recommended_reserve_kwh"]),
                potentially_tradable_energy_kwh=_number(
                    audit["potentially_tradable_kwh"]
                ),
                confidence=confidence_json.get("overall")
                or {
                    "rating": audit["confidence"],
                    "score": audit["confidence_score"],
                },
                readiness=bool(audit["ready_for_manual_review"]),
                opportunity_state=audit["opportunity_state"],
                first_candidate=audit["first_candidate_json"],
                effective_boundary=audit["effective_boundary_json"],
                horizon_start_utc=_utc(audit["forecast_start_utc"]),
                horizon_end_utc=_utc(audit["forecast_end_utc"]),
                persisted_fields=list(audit.keys()),
                ev_vehicle_soc_percent=(
                    _number(latest.get("ev_vehicle_soc_percent")) if latest else None
                ),
                forecast_calibration_status=calibration.status,
                calibration_warning=calibration_warning,
                tradable_energy_is_calibrated=tradable_calibrated,
                tradable_calibration_reason=tradable_reason,
                linked_forecast_identity_matches_calibration=linked_identity_matches,
                calibration_identity=calibration.current_identity.model_dump(),
                calibration_wape_percent=calibration.metrics.wape_percent,
                calibration_signed_energy_error_kwh=(
                    calibration.metrics.signed_energy_error_kwh
                ),
                cumulative_underforecast_kwh=(calibration.cumulative_underforecast_kwh),
                empirical_underforecast_p90_kwh=(
                    calibration.p90_cumulative_underforecast_kwh
                ),
                empirical_underforecast_p95_kwh=calibration.p95_cumulative_underforecast_kwh,
            )
        if run is None:
            return ReserveResponse(
                available=False,
                message="No persisted advisory reserve estimate is available.",
            )
        metadata = run.get("metadata_json") or {}
        supported = [
            name
            for name in (
                "current_state_source",
                "gross_reserve_requirement_kwh",
                "capacity_capped_reserve_kwh",
                "household_demand_confidence",
                "overall_reserve_confidence",
            )
            if name in metadata
        ]
        return ReserveResponse(
            available=True,
            forecast_run_id=run["id"],
            calculation_timestamp_utc=_utc(run["created_at_utc"]),
            state_source=metadata.get("current_state_source"),
            expected_household_demand_kwh=_number(
                run.get("expected_household_demand_kwh")
            ),
            gross_reserve_requirement_kwh=_number(
                metadata.get("gross_reserve_requirement_kwh")
            ),
            capacity_capped_reserve_kwh=_number(
                metadata.get("capacity_capped_reserve_kwh")
            ),
            confidence=metadata.get("overall_reserve_confidence"),
            horizon_start_utc=_utc(run["horizon_start_utc"]),
            horizon_end_utc=_utc(run["horizon_end_utc"]),
            forecast_tier_counts=run["tier_counts"],
            persisted_fields=supported,
            ev_vehicle_soc_percent=(
                _number(latest.get("ev_vehicle_soc_percent")) if latest else None
            ),
            forecast_calibration_status=calibration.status,
            calibration_warning=calibration_warning,
            tradable_energy_is_calibrated=tradable_calibrated,
            tradable_calibration_reason=tradable_reason,
            linked_forecast_identity_matches_calibration=linked_identity_matches,
            calibration_identity=calibration.current_identity.model_dump(),
            calibration_wape_percent=calibration.metrics.wape_percent,
            calibration_signed_energy_error_kwh=(
                calibration.metrics.signed_energy_error_kwh
            ),
            cumulative_underforecast_kwh=calibration.cumulative_underforecast_kwh,
            empirical_underforecast_p90_kwh=(
                calibration.p90_cumulative_underforecast_kwh
            ),
            empirical_underforecast_p95_kwh=calibration.p95_cumulative_underforecast_kwh,
        )

    def data_quality(
        self,
        *,
        range_name: str = "30d",
        start: datetime | None = None,
        end: datetime | None = None,
        now: datetime | None = None,
    ) -> DataQualityResponse:
        start_utc, end_utc = resolve_window(
            range_name=range_name, start=start, end=end, now=now
        )
        start_utc, end_utc = observation_window(
            start_utc, end_utc, preset=start is None, range_name=range_name
        )
        with self._repository() as repository:
            rows = repository.dashboard_observation_rows_read_only(
                start=start_utc,
                end=end_utc,
                columns=OBSERVATION_COLUMNS,
                limit=MAX_OBSERVATION_ROWS,
            )
            reserve = repository.latest_reserve_run_read_only()
            scheduled = repository.latest_scheduled_forecast_metadata_read_only()
        slots = [_utc(row["slot_utc"]) for row in rows]
        gap = calculate_gap_report(slots, start=start_utc, end=end_utc)
        recent_gap = calculate_gap_report(
            slots,
            start=max(start_utc, end_utc - timedelta(hours=24) + timedelta(minutes=5)),
            end=end_utc,
        )
        health_rows = []
        for row in rows:
            item = dict(row)
            item["overall_health_score"] = item.get("health_score")
            health_rows.append(item)
        issue_summary = summarize_health_issues(health_rows)
        domain_health = {}
        for domain in ("telemetry", "price", "solar", "weather", "flow", "overall"):
            flag = "is_healthy" if domain == "overall" else f"{domain}_is_healthy"
            domain_health[domain] = {
                "healthy_count": sum(bool(row.get(flag)) for row in rows),
                "unhealthy_count": sum(not bool(row.get(flag)) for row in rows),
                **issue_summary[domain],
            }
        eligible_rows = [row for row in rows if row["baseline_training_eligible"]]
        ineligible = Counter(
            str(row.get("baseline_exclusion_reason") or "unspecified")
            for row in rows
            if not row["baseline_training_eligible"]
        )
        complete_days, complete_overnights = _complete_periods(eligible_rows)
        scheduled_metadata = (scheduled or {}).get("metadata_json") or {}
        scheduled_input = scheduled_metadata.get("input_summary") or {}
        contributions = scheduled_input.get("tier_contributions") or {}
        tier_counts = (
            {
                name: int(value.get("slot_count", 0))
                for name, value in contributions.items()
            }
            if contributions
            else (reserve or {}).get("tier_counts", {})
        )
        tier_total = sum(tier_counts.values())
        tier_share = (
            {
                "exact": round(tier_counts.get("tier1_exact", 0) / tier_total, 4),
                "grouped": round(
                    (
                        tier_counts.get("tier2_day_type_30m", 0)
                        + tier_counts.get("tier3_all_days_30m", 0)
                    )
                    / tier_total,
                    4,
                ),
                "recent": round(
                    tier_counts.get("tier4_recent_band", 0) / tier_total, 4
                ),
                "fallback": round(tier_counts.get("tier5_fallback", 0) / tier_total, 4),
            }
            if tier_total
            else {}
        )
        direct_ev = any(
            row.get("ev_source") == "charger" and row.get("ev_power_w") is not None
            for row in rows
        )
        training_policy = str(
            scheduled_metadata.get(
                "training_policy",
                getattr(self.health, "demand_training_policy", "legacy_all_eligible"),
            )
        )
        provenance = summarize_training_provenance(
            all_rows=rows,
            selected_rows=[
                (_utc(row["slot_utc"]), classify_training_cohort(dict(row)))
                for row in eligible_rows
            ],
            policy=training_policy,
        )
        latest = rows[-1] if rows else {}
        latest_domains = latest.get("health_domains_json") or {}
        latest_ev_health = (
            latest_domains.get("ev", {}) if isinstance(latest_domains, dict) else {}
        )
        ev_configured = bool(
            latest_ev_health.get("configured")
            or latest.get("ev_source") == "byd_vehicle_cloud"
        )
        known_excluded = sum(
            row.get("baseline_exclusion_reason")
            in {
                "known_ev_session_without_ac_power",
                "known_ev_session_without_ev_power",
                "ev_active_power_unknown",
            }
            for row in rows
        )
        confidence = Counter(str(row["sign_convention_confidence"]) for row in rows)
        residuals = [
            abs(value)
            for row in rows
            if (value := _number(row.get("balance_residual_w"))) is not None
        ]
        residual_rows = sorted(
            (
                {
                    "slot_utc": _utc(row["slot_utc"]).isoformat(),
                    "residual_w": _number(row.get("balance_residual_w")),
                    "house_consumption_w": _number(row.get("house_consumption_w")),
                    "pv_power_w": _number(row.get("pv_power_w")),
                    "grid_import_power_w": _number(row.get("grid_import_power_w")),
                    "battery_charge_power_w": _number(
                        row.get("battery_charge_power_w")
                    ),
                }
                for row in rows
                if _number(row.get("balance_residual_w")) is not None
            ),
            key=lambda item: abs(float(item["residual_w"])),
            reverse=True,
        )
        tolerance = float(getattr(self.health, "balance_tolerance_w", 250.0))
        anomalies = [
            item for item in residual_rows if abs(float(item["residual_w"])) > tolerance
        ]
        return DataQualityResponse(
            incidents=collection_incidents(rows, start_utc, end_utc),
            weather_measurements_present=any(
                row.get("temperature_c") is not None for row in rows
            ),
            range_start_utc=start_utc,
            range_end_utc=end_utc,
            total_observations=len(rows),
            expected_five_minute_slots=gap["expected_slots"],
            collected_slots=gap["collected_slots"],
            missing_slots=gap["missing_slots"],
            coverage_percent=gap["coverage_percent"],
            longest_gap_minutes=gap["longest_gap_minutes"],
            longest_gap_start_utc=_optional_utc(gap["longest_gap_start"]),
            longest_gap_end_utc=_optional_utc(gap["longest_gap_end"]),
            first_gap=gap["first_missing_period"],
            last_gap=gap["last_missing_period"],
            domain_health=domain_health,
            complete_calendar_days=complete_days,
            complete_overnight_periods=complete_overnights,
            eligible_baseline_rows=len(eligible_rows),
            ineligible_baseline_rows_by_reason=dict(ineligible),
            materially_negative_household_demand_rows=sum(
                _number(row.get("house_consumption_w")) is not None
                and float(row["house_consumption_w"]) < -1.0
                for row in rows
            ),
            forecast_tier_usage=tier_counts,
            forecast_tier_share=tier_share,
            independent_ev_telemetry_available=direct_ev,
            ev_contamination_warning=provenance.unidentified_ev_contamination_risk,
            ev_integration_configured=ev_configured,
            ev_telemetry_available=bool(latest_ev_health.get("available")),
            ev_telemetry_fresh=latest.get("ev_telemetry_fresh"),
            independent_ac_charger_power_available=direct_ev,
            known_charging_rows_excluded=known_excluded,
            configured_grid_power_sign=str(
                getattr(self.health, "grid_power_sign", "unknown")
            ),
            configured_battery_power_sign=str(
                getattr(self.health, "battery_power_sign", "unknown")
            ),
            configured_sign_confidence=str(
                getattr(self.health, "sign_convention_confidence", "unconfirmed")
            ),
            configured_sign_supporting_samples=int(
                getattr(self.health, "sign_convention_supporting_samples", 0)
            ),
            configured_balance_tolerance_w=float(
                getattr(self.health, "balance_tolerance_w", 250.0)
            ),
            sign_convention_confidence=dict(confidence),
            average_absolute_balance_residual_w=(
                sum(residuals) / len(residuals) if residuals else None
            ),
            residual_median_w=_percentile(residuals, 50),
            residual_p95_w=_percentile(residuals, 95),
            residual_max_w=max(residuals) if residuals else None,
            rows_above_tolerance=len(anomalies),
            latest_anomaly=(
                max(anomalies, key=lambda item: str(item["slot_utc"]))
                if anomalies
                else None
            ),
            top_recent_anomalies=anomalies[:10],
            weather_features=(
                "available"
                if any(row.get("temperature_c") is not None for row in rows)
                else "unavailable"
            ),
            training_policy=training_policy,
            training_cohort_counts={
                "verified_non_ev": provenance.verified_non_ev_count,
                "direct_ev_separated": provenance.direct_ev_separated_count,
                "pre_ev_telemetry_unknown": provenance.pre_ev_unknown_count,
                "suspected_historical_ev": provenance.suspected_unreviewed_count,
                "unknown": provenance.unknown_count,
            },
            verified_share=provenance.verified_share,
            unverified_share=provenance.unverified_share,
            contamination_reason=provenance.contamination_reason,
            first_verified_ev_telemetry_utc=(
                provenance.first_verified_ev_telemetry_utc
            ),
            exact_slots_currently_qualified=int(
                scheduled_input.get("exact_slots_currently_qualified", 0)
            ),
            exact_slot_coverage_percent=float(
                scheduled_input.get("exact_slot_coverage_percent", 0)
            ),
            historic_missing_slots=gap["missing_slots"],
            current_24h_coverage_percent=recent_gap["coverage_percent"],
            current_collection_healthy=(
                bool(slots)
                and (end_utc - max(slots)).total_seconds() <= 15 * 60
                and recent_gap["coverage_percent"] >= 95
            ),
        )


def _percentile(values: list[float], percentile: int) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile / 100
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = index - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def resolve_window(
    *,
    range_name: str,
    start: datetime | None,
    end: datetime | None,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Validate a named or custom UTC query range."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    if (start is None) != (end is None):
        raise DashboardQueryError(
            "invalid_time_range", "Custom start and end must be supplied together."
        )
    if start is None:
        duration = RANGE_DURATIONS.get(range_name)
        if duration is None:
            raise DashboardQueryError(
                "invalid_range", "Range must be 6h, 24h, 48h, 7d, 14d, or 30d."
            )
        return current - duration, current
    _require_aware(start)
    _require_aware(end)
    start_utc = start.astimezone(UTC)
    end_utc = end.astimezone(UTC)
    if start_utc >= end_utc:
        raise DashboardQueryError(
            "invalid_time_range", "Start must be earlier than end."
        )
    if end_utc - start_utc > MAX_RANGE:
        raise DashboardQueryError(
            "range_too_large", "Dashboard queries are limited to 31 days."
        )
    return start_utc, end_utc


def observation_window(
    start: datetime, end: datetime, *, preset: bool, range_name: str
) -> tuple[datetime, datetime]:
    """Inclusive canonical slots; preset windows allow 60s for collection to finish."""
    interval = timedelta(minutes=5)
    if preset:
        latest = end - timedelta(seconds=60)
        effective_end = latest.replace(
            minute=latest.minute // 5 * 5, second=0, microsecond=0
        )
        return effective_end - RANGE_DURATIONS[range_name] + interval, effective_end
    floor_start = start.replace(minute=start.minute // 5 * 5, second=0, microsecond=0)
    effective_start = floor_start + interval if floor_start < start else floor_start
    effective_end = end.replace(minute=end.minute // 5 * 5, second=0, microsecond=0)
    if effective_end < effective_start:
        raise DashboardQueryError(
            "empty_slot_range", "Range contains no five-minute slots."
        )
    return effective_start, effective_end


def resolve_resolution(start: datetime, end: datetime, requested: str) -> str:
    """Choose or validate a resolution that cannot exceed the response cap."""
    if requested == "auto":
        for name in ("5m", "15m", "30m", "1h"):
            if (
                _bucket_count(start, end, RESOLUTION_MINUTES[name])
                <= MAX_RETURNED_POINTS
            ):
                return name
        raise DashboardQueryError("too_many_points", "Range exceeds the point limit.")
    if requested not in RESOLUTION_MINUTES:
        raise DashboardQueryError(
            "invalid_resolution", "Resolution must be auto, 5m, 15m, 30m, or 1h."
        )
    if _bucket_count(start, end, RESOLUTION_MINUTES[requested]) > MAX_RETURNED_POINTS:
        raise DashboardQueryError(
            "too_many_points",
            "Requested resolution would exceed the 2500-point response limit.",
        )
    return requested


def aggregate_timeseries(
    rows: list[dict[str, Any]], *, start: datetime, end: datetime, resolution: str
) -> list[TimeseriesPoint]:
    """Aggregate power/prices by mean, SOC by last value, and preserve empty gaps."""
    minutes = RESOLUTION_MINUTES[resolution]
    interval = timedelta(minutes=minutes)
    origin = start.replace(
        minute=(start.minute // minutes) * minutes, second=0, microsecond=0
    )
    buckets: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        slot = _utc(row["slot_utc"])
        if slot < start or slot > end:
            continue
        index = int((slot - origin).total_seconds() // interval.total_seconds())
        if index >= 0:
            buckets[origin + interval * index].append(row)
    result = []
    cursor = origin
    while cursor <= end:
        values = buckets.get(cursor, [])
        result.append(
            TimeseriesPoint(
                timestamp_utc=cursor,
                has_observation=bool(values),
                healthy=(
                    all(bool(row["is_healthy"]) for row in values) if values else None
                ),
                house_consumption_w=_average(values, "house_consumption_w"),
                baseline_house_consumption_w=_average(
                    values, "baseline_house_consumption_w"
                ),
                pv_power_w=_average(values, "pv_power_w"),
                battery_soc_percent=_last(values, "battery_soc_percent"),
                battery_charge_power_w=_average(values, "battery_charge_power_w"),
                battery_discharge_power_w=_average(values, "battery_discharge_power_w"),
                grid_import_power_w=_average(values, "grid_import_power_w"),
                grid_export_power_w=_average(values, "grid_export_power_w"),
                amber_buy_price_aud_per_kwh=_average(
                    values, "amber_import_price_per_kwh"
                ),
                amber_sell_price_aud_per_kwh=_average(
                    values, "amber_export_price_per_kwh"
                ),
                ev_vehicle_soc_percent=_last(values, "ev_vehicle_soc_percent"),
                ev_charging_active=_last_bool(values, "ev_charging_active"),
                ev_plugged_in=_last_bool(values, "ev_plugged_in"),
                sign_convention_status=_last_text(values, "sign_convention_status"),
            )
        )
        cursor += interval
    return result


def _domain(row: dict[str, Any], name: str) -> HealthDomain:
    return HealthDomain(
        healthy=bool(row.get(f"{name}_is_healthy")),
        score_percent=_number(row.get(f"{name}_health_score")),
    )


def _average(rows: list[dict[str, Any]], name: str) -> float | None:
    values = [_number(row.get(name)) for row in rows]
    present = [value for value in values if value is not None]
    return sum(present) / len(present) if present else None


def _last(rows: list[dict[str, Any]], name: str) -> float | None:
    for row in reversed(rows):
        value = _number(row.get(name))
        if value is not None:
            return value
    return None


def _last_bool(rows: list[dict[str, Any]], name: str) -> bool | None:
    for row in reversed(rows):
        value = row.get(name)
        if value is not None:
            return bool(value)
    return None


def _last_text(rows: list[dict[str, Any]], name: str) -> str | None:
    for row in reversed(rows):
        value = row.get(name)
        if value is not None:
            return str(value)
    return None


def _bucket_count(start: datetime, end: datetime, minutes: int) -> int:
    origin = start.replace(
        minute=(start.minute // minutes) * minutes, second=0, microsecond=0
    )
    return int((end - origin).total_seconds() // (minutes * 60)) + 1


def _complete_periods(rows: list[dict[str, Any]]) -> tuple[int, int]:
    slots_by_day: dict[Any, set[int]] = defaultdict(set)
    for row in rows:
        local = row["observed_at_local"]
        if isinstance(local, str):
            local = datetime.fromisoformat(local.replace("Z", "+00:00"))
        slots_by_day[local.date()].add(local.hour * 12 + local.minute // 5)
    complete_days = sum(len(slots) >= 288 * 0.9 for slots in slots_by_day.values())
    overnights = sum(
        len({slot for slot in slots if slot < 72}) >= 72 * 0.9
        for slots in slots_by_day.values()
    )
    return complete_days, overnights


def _accuracy_metric(rows: list[dict[str, Any]]) -> AccuracyMetric:
    signed = [
        float(row["signed_error"])
        for row in rows
        if row.get("signed_error") is not None and row.get("health_eligible") is True
    ]
    total = len(rows)
    count = len(signed)
    return AccuracyMetric(
        sample_count=count,
        total_count=total,
        coverage_percent=round(count / total * 100, 2) if total else 0.0,
        mae=sum(abs(value) for value in signed) / count if count else None,
        bias=sum(signed) / count if count else None,
        rmse=(
            math.sqrt(sum(value * value for value in signed) / count) if count else None
        ),
    )


def _attempt_json(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    result = dict(row)
    for name in ("scheduled_for_utc", "started_at_utc", "finished_at_utc"):
        if result.get(name) is not None:
            result[name] = _utc(result[name]).isoformat()
    return result


def _retention_health(
    enabled: bool,
    latest: dict[str, Any] | None,
    diagnostics: dict[str, Any],
) -> str:
    if not enabled:
        return "disabled"
    if not diagnostics.get("steady_state_capacity_ok", False):
        return "unhealthy_capacity"
    return "healthy" if latest and latest.get("status") == "success" else "pending"


def _number(value: Any) -> float | None:
    if value is None:
        return None
    numeric = float(value)
    return numeric if math.isfinite(numeric) else None


def _utc(value: Any) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require_aware(value)
    return value.astimezone(UTC)


def _optional_utc(value: Any) -> datetime | None:
    return _utc(value) if value is not None else None


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise DashboardQueryError(
            "timezone_required", "Dashboard timestamps must include a timezone."
        )
