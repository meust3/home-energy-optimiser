"""Home Assistant App configuration, readiness checks, and secret-safe health."""

import json
import os
import threading
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr, ValidationError, model_validator
from sqlalchemy.engine import URL

from energy_optimizer import entity_ids
from energy_optimizer.config import ConfigurationError
from energy_optimizer.data_validation import INVALID_NEGATIVE_HOUSEHOLD_DEMAND
from energy_optimizer.db.migrations import current_revision, expected_revision
from energy_optimizer.db.redaction import redact_database_urls
from energy_optimizer.home_assistant import HomeAssistantClient, redact_secret
from energy_optimizer.models import (
    BatterySignConvention,
    ConfidenceLevel,
    GridSignConvention,
    HomeAssistantState,
)
from energy_optimizer.parsing import parse_number
from energy_optimizer.persistence import ApplicationRepository, open_repository
from energy_optimizer.solar_headroom_replay import VehicleChargeTarget
from energy_optimizer.timestamps import aware_datetime

SUPERVISOR_CORE_API_URL = "http://supervisor/core/api"
APP_VERSION = "0.8.21"
HEALTH_PORT = 8099
OPTIONS_PATH_ENV = "HOME_ENERGY_APP_OPTIONS_PATH"
SUPERVISOR_OPTIONS_PATH = Path("/data/options.json")
EPHEMERAL_OPTIONS_PATH = Path("/run/home-energy-optimiser/options.json")


class HomeAssistantAppOptions(BaseModel):
    """Validated values read from Supervisor-managed ``/data/options.json``."""

    db_host: str = Field(min_length=1)
    db_port: int = Field(default=55432, ge=1, le=65535)
    db_name: str = Field(default="home_energy", min_length=1)
    db_user: str = Field(default="energy_app", min_length=1)
    db_password: SecretStr
    timezone: str = "Australia/Brisbane"
    health_max_observation_age_seconds: int = Field(default=900, ge=300)
    grid_power_sign: GridSignConvention = "unknown"
    battery_power_sign: BatterySignConvention = "unknown"
    sign_convention_confidence: ConfidenceLevel = "unconfirmed"
    sign_convention_supporting_samples: int = Field(default=0, ge=0)
    balance_tolerance_w: float = Field(default=250.0, gt=0)
    maximum_plausible_pv_power_w: float = Field(default=20000.0, gt=0)
    ev_chart_charger_prefix: str = Field(
        default="", pattern=r"^(?:sensor\.ev_charger_[a-z0-9_]+)?$"
    )
    ev_guard_enabled: bool = Field(default=False, strict=True)
    ev_guard_notify_service: str = Field(
        default="", pattern=r"^(?:mobile_app_[a-z0-9_]+)?$", repr=False
    )
    ev_guard_charger_switch: str = Field(
        default="",
        pattern=r"^(?:switch\.ev_charger_[a-z0-9_]+_start_charging)?$",
        repr=False,
    )
    ev_validation_start: str = ""
    ev_validation_reference: str = Field(
        default="", pattern=r"^(?:sensor\.[a-z0-9_]+)?$"
    )

    @model_validator(mode="after")
    def validate_ev_comparison(self):
        if self.ev_validation_start or self.ev_validation_reference:
            if (
                not self.ev_chart_charger_prefix
                or not self.ev_validation_reference
                or not self.ev_validation_start
            ):
                raise ValueError(
                    "EV validation requires the prefix, reference and cohort start"
                )
            aware_datetime(self.ev_validation_start)
            if self.ev_validation_reference in {
                entity_ids.GOODWE_HOUSE_CONSUMPTION,
                self.ev_chart_charger_prefix + "_session_energy",
                self.ev_chart_charger_prefix + "_charging_power",
            }:
                raise ValueError(
                    "EV validation requires an independent household reference"
                )
        return self

    goodwe_soc_timestamp_enabled: bool = False
    arbitrage_capture_enabled: bool = False
    arbitrage_research_profile_json: str = ""
    context_collection_enabled: bool = False
    context_mapping_json: str = ""
    weather_collection_enabled: bool = False
    weather_provider_cap_confirmed: bool = False
    weather_provider_daily_cap: Literal[1000] = 1000
    weather_openweather_api_key: SecretStr = Field(default=SecretStr(""), repr=False)
    weather_latitude: float | None = Field(
        default=None, ge=-90, le=90, allow_inf_nan=False, repr=False
    )
    weather_longitude: float | None = Field(
        default=None, ge=-180, le=180, allow_inf_nan=False, repr=False
    )
    ev_vehicle_enabled: bool = False
    ev_charging_entity: str = ""
    ev_plugged_entity: str = ""
    ev_online_entity: str = ""
    ev_soc_entity: str = ""
    ev_battery_power_entity: str = ""
    ev_telemetry_updated_entity: str = ""
    ev_location_entity: str = ""
    ev_home_state: str = Field(default="home", min_length=1)
    ev_telemetry_stale_seconds: int = Field(default=900, gt=0)
    forecast_operations_enabled: bool = False
    forecast_interval_minutes: int = Field(default=30, ge=15, le=1440)
    forecast_horizon_hours: int = Field(default=24, ge=1, le=168)
    forecast_alignment_minutes: int = Field(default=30)
    forecast_scoring_delay_minutes: int = Field(default=10, ge=0, le=1440)
    forecast_max_runtime_seconds: int = Field(default=120, ge=30, le=900)
    reserve_snapshot_enabled: bool = True
    demand_training_policy: Literal[
        "legacy_all_eligible", "verified_preferred", "verified_only"
    ] = "verified_preferred"
    forecast_point_retention_days: int = Field(default=90, ge=30, le=3650)
    forecast_run_retention_days: int = Field(default=365, ge=90, le=3650)
    retention_enabled: bool = False
    calibration_window_days: int = Field(default=30, ge=1, le=365)
    calibration_min_complete_days: int = Field(default=7, ge=1, le=365)
    calibration_complete_day_coverage_percent: float = Field(default=95.0, gt=0, le=100)
    calibration_min_weekday_days: int = Field(default=5, ge=0, le=365)
    calibration_min_weekend_days: int = Field(default=1, ge=0, le=365)
    shadow_decisioning_enabled: bool = False
    shadow_allow_non_hold_recommendations: bool = False
    shadow_decision_interval_minutes: int = Field(default=30, ge=5, le=1440)
    shadow_decision_max_runtime_seconds: int = Field(default=60, ge=5, le=900)
    shadow_min_expected_value_aud: float = Field(default=0.25, ge=0)
    shadow_outcome_scoring_delay_minutes: int = Field(default=10, ge=0, le=1440)
    shadow_max_analysis_horizon_hours: int = Field(default=24, ge=1, le=168)
    shadow_max_export_power_w: float = Field(default=0, ge=0)
    shadow_max_discharge_power_w: float = Field(default=0, ge=0)
    shadow_import_limit_w: float = Field(default=0, ge=0)
    shadow_discharge_efficiency: float = Field(default=0.95, gt=0, le=1)
    solar_headroom_enabled: bool = False
    solar_headroom_ev_only: bool = True
    solar_headroom_charger_kw: float = Field(default=0, ge=0, allow_inf_nan=False)
    ev_target_percent: float = Field(default=0, ge=0, le=100, allow_inf_nan=False)
    ev_usable_kwh: float = Field(default=0, ge=0, allow_inf_nan=False)
    ev_weekday_departure: str = ""
    ev_weekend_departure: str = ""
    ev_energy_required_entity: str = Field(
        default="", pattern=r"^(?:(?:sensor|input_number)\.[a-z0-9_]+)?$"
    )
    ev_ready_by_entity: str = Field(
        default="", pattern=r"^(?:(?:sensor|input_datetime)\.[a-z0-9_]+)?$"
    )

    @property
    def vehicle_target(self) -> VehicleChargeTarget | None:
        return VehicleChargeTarget.from_settings(
            target_percent=self.ev_target_percent,
            usable_kwh=self.ev_usable_kwh,
            weekday_departure=self.ev_weekday_departure,
            weekend_departure=self.ev_weekend_departure,
        )

    @model_validator(mode="after")
    def validate_forecast_schedule(self):
        # Validate the entire target before the forecast worker is started.
        _ = self.vehicle_target
        if self.forecast_alignment_minutes not in {5, 10, 15, 20, 30, 60}:
            raise ValueError("unsupported forecast alignment")
        if self.forecast_interval_minutes % self.forecast_alignment_minutes:
            raise ValueError("forecast interval must be a multiple of alignment")
        if (
            self.shadow_decisioning_enabled
            and self.shadow_decision_interval_minutes != self.forecast_interval_minutes
        ):
            raise ValueError(
                "shadow decision interval must match the forecast interval"
            )
        if self.shadow_decisioning_enabled and not self.forecast_operations_enabled:
            raise ValueError("shadow decisioning requires forecast operations")
        if self.shadow_decisioning_enabled and not self.reserve_snapshot_enabled:
            raise ValueError("shadow decisioning requires reserve snapshots")
        if self.solar_headroom_enabled and not self.shadow_decisioning_enabled:
            raise ValueError("solar headroom requires shadow decisioning")
        return self

    @model_validator(mode="after")
    def validate_ev_guard(self) -> "HomeAssistantAppOptions":
        """Bind the optional EV guard to the monitored station and reviewed policy."""
        charger = self.ev_chart_charger_prefix.removeprefix("sensor.")
        if self.ev_guard_charger_switch and (
            not charger
            or self.ev_guard_charger_switch != f"switch.{charger}_start_charging"
        ):
            raise ValueError("EV guard switch must match the monitored charger")
        if not self.ev_guard_enabled:
            return self
        if not self.ev_guard_charger_switch or not self.ev_guard_notify_service:
            raise ValueError("EV guard requires a charger switch and phone alerts")
        if not (
            self.solar_headroom_enabled
            and self.solar_headroom_ev_only
            and self.ev_vehicle_enabled
            and not self.shadow_allow_non_hold_recommendations
            and self.sign_convention_confidence != "unconfirmed"
            and 0 < self.solar_headroom_charger_kw <= 7
            and 0 < self.shadow_max_discharge_power_w <= 9999
        ):
            raise ValueError(
                "EV guard requires EV-only planning and confirmed power limits"
            )
        if not (
            self.timezone == "Australia/Brisbane"
            and self.ev_target_percent == 100
            and self.ev_weekday_departure == self.ev_weekend_departure == "07:00"
        ):
            raise ValueError(
                "EV guard requires a 100% target and daily 07:00 Brisbane cutoff"
            )
        return self

    @model_validator(mode="after")
    def sign_settings_are_consistent(self) -> "HomeAssistantAppOptions":
        """Require either the safe unknown defaults or one confirmed sign pair."""
        grid_unknown = self.grid_power_sign == "unknown"
        battery_unknown = self.battery_power_sign == "unknown"
        if grid_unknown != battery_unknown:
            raise ValueError(
                "grid and battery power signs must both be known or unknown"
            )
        if grid_unknown:
            if self.sign_convention_confidence != "unconfirmed":
                raise ValueError("unknown power signs require unconfirmed confidence")
            if self.sign_convention_supporting_samples != 0:
                raise ValueError("unknown power signs require zero supporting samples")
            return self
        if self.sign_convention_confidence == "unconfirmed":
            raise ValueError("configured power signs require confirmed confidence")
        if self.sign_convention_supporting_samples == 0:
            raise ValueError("configured power signs require supporting samples")
        return self


def load_app_options(
    path: Path | None = None,
) -> HomeAssistantAppOptions:
    """Read App options, report safe failure classes, and remove runtime copies."""
    options_path = path or Path(
        os.getenv(OPTIONS_PATH_ENV, str(SUPERVISOR_OPTIONS_PATH))
    )
    try:
        raw_options = options_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigurationError(
            "Unable to read Home Assistant App options file: file not found"
        ) from None
    except PermissionError:
        raise ConfigurationError(
            "Unable to read Home Assistant App options file: permission denied"
        ) from None
    except OSError:
        raise ConfigurationError(
            "Unable to read Home Assistant App options file: operating system error"
        ) from None

    try:
        payload = json.loads(raw_options)
    except json.JSONDecodeError:
        raise ConfigurationError(
            "Home Assistant App options contain malformed JSON"
        ) from None

    try:
        options = HomeAssistantAppOptions.model_validate(payload)
    except ValidationError:
        raise ConfigurationError(
            "Home Assistant App options failed schema validation"
        ) from None

    if not options.db_password.get_secret_value():
        raise ConfigurationError(
            "Home Assistant App options require a non-empty database password"
        )

    if options_path == EPHEMERAL_OPTIONS_PATH:
        try:
            options_path.unlink()
        except OSError:
            raise ConfigurationError(
                "Home Assistant App options loaded but the ephemeral copy could "
                "not be removed"
            ) from None
    return options


def postgresql_url(options: HomeAssistantAppOptions) -> str:
    """Build the sole App database URL with SQLAlchemy URL encoding."""
    return URL.create(
        "postgresql+psycopg",
        username=options.db_user,
        password=options.db_password.get_secret_value(),
        host=options.db_host,
        port=options.db_port,
        database=options.db_name,
    ).render_as_string(hide_password=False)


def app_environment(
    options: HomeAssistantAppOptions, *, supervisor_token: str | None = None
) -> dict[str, str]:
    """Create the App process environment without any SQLite fallback."""
    token = (supervisor_token or os.getenv("SUPERVISOR_TOKEN", "")).strip()
    if not token:
        raise ConfigurationError(
            "SUPERVISOR_TOKEN is unavailable; homeassistant_api must be enabled"
        )
    environment = {
        "HA_URL": SUPERVISOR_CORE_API_URL,
        "HA_TOKEN": token,
        "DATABASE_URL": postgresql_url(options),
        "TIMEZONE": options.timezone,
        "GRID_POWER_SIGN": options.grid_power_sign,
        "BATTERY_POWER_SIGN": options.battery_power_sign,
        "SIGN_CONVENTION_CONFIDENCE": options.sign_convention_confidence,
        "SIGN_CONVENTION_SUPPORTING_SAMPLES": str(
            options.sign_convention_supporting_samples
        ),
        "BALANCE_TOLERANCE_W": str(options.balance_tolerance_w),
        "MAXIMUM_PLAUSIBLE_PV_POWER_W": str(options.maximum_plausible_pv_power_w),
        "GOODWE_SOC_TIMESTAMP_ENABLED": str(
            options.goodwe_soc_timestamp_enabled
        ).lower(),
        "EV_CHART_CHARGER_PREFIX": options.ev_chart_charger_prefix,
        "EV_VEHICLE_ENABLED": str(options.ev_vehicle_enabled).lower(),
        "ARBITRAGE_RESEARCH_PROFILE_JSON": options.arbitrage_research_profile_json,
        "ARBITRAGE_CAPTURE_ENABLED": str(options.arbitrage_capture_enabled).lower(),
        "CONTEXT_COLLECTION_ENABLED": str(options.context_collection_enabled).lower(),
        "CONTEXT_MAPPING_JSON": options.context_mapping_json,
        "EV_CHARGING_ENTITY": options.ev_charging_entity.strip(),
        "EV_ENERGY_REQUIRED_ENTITY_ID": options.ev_energy_required_entity,
        "EV_READY_BY_ENTITY_ID": options.ev_ready_by_entity,
        "EV_PLUGGED_ENTITY": options.ev_plugged_entity.strip(),
        "EV_ONLINE_ENTITY": options.ev_online_entity.strip(),
        "EV_SOC_ENTITY": options.ev_soc_entity.strip(),
        "EV_BATTERY_POWER_ENTITY": options.ev_battery_power_entity.strip(),
        "EV_TELEMETRY_UPDATED_ENTITY": options.ev_telemetry_updated_entity.strip(),
        "EV_LOCATION_ENTITY": options.ev_location_entity.strip(),
        "EV_HOME_STATE": options.ev_home_state.strip(),
        "EV_TELEMETRY_STALE_SECONDS": str(options.ev_telemetry_stale_seconds),
        "FORECAST_OPERATIONS_ENABLED": str(options.forecast_operations_enabled).lower(),
        "FORECAST_INTERVAL_MINUTES": str(options.forecast_interval_minutes),
        "FORECAST_HORIZON_HOURS": str(options.forecast_horizon_hours),
        "FORECAST_ALIGNMENT_MINUTES": str(options.forecast_alignment_minutes),
        "FORECAST_SCORING_DELAY_MINUTES": str(options.forecast_scoring_delay_minutes),
        "FORECAST_MAX_RUNTIME_SECONDS": str(options.forecast_max_runtime_seconds),
        "RESERVE_SNAPSHOT_ENABLED": str(options.reserve_snapshot_enabled).lower(),
        "DEMAND_TRAINING_POLICY": options.demand_training_policy,
        "FORECAST_POINT_RETENTION_DAYS": str(options.forecast_point_retention_days),
        "FORECAST_RUN_RETENTION_DAYS": str(options.forecast_run_retention_days),
        "RETENTION_ENABLED": str(options.retention_enabled).lower(),
        "CALIBRATION_WINDOW_DAYS": str(options.calibration_window_days),
        "CALIBRATION_MIN_COMPLETE_DAYS": str(options.calibration_min_complete_days),
        "CALIBRATION_COMPLETE_DAY_COVERAGE_PERCENT": str(
            options.calibration_complete_day_coverage_percent
        ),
        "CALIBRATION_MIN_WEEKDAY_DAYS": str(options.calibration_min_weekday_days),
        "CALIBRATION_MIN_WEEKEND_DAYS": str(options.calibration_min_weekend_days),
    }
    return environment


def redact_runtime_error(value: Any, *secrets: str | None) -> str:
    """Redact database URLs and runtime-only credentials from an error."""
    message = redact_database_urls(value)
    for secret in secrets:
        message = redact_secret(message, secret or "")
    return message


def validate_startup(
    *,
    database_url: str,
    ha_url: str,
    ha_token: str,
    request_timeout_seconds: float = 10.0,
    repository_factory=open_repository,
    client_factory=HomeAssistantClient,
) -> None:
    """Fail closed unless PostgreSQL, schema, and read-only HA access are ready."""
    if not database_url.startswith("postgresql+psycopg://"):
        raise ConfigurationError(
            "Home Assistant App requires PostgreSQL; SQLite fallback is disabled"
        )
    repository: ApplicationRepository = repository_factory(database_url)
    try:
        repository.ping()
        found = current_revision(repository.engine)
        wanted = expected_revision()
        if found != wanted:
            raise ConfigurationError(
                f"Database schema revision {wanted} expected; found {found or 'none'}. "
                "Run database migration before restarting the App."
            )
        required_tables = {
            "observations",
            "forecast_runs",
            "forecast_points",
            "observation_derivations",
            "ev_session_annotations",
            "ev_session_annotation_rows",
            "forecast_point_scores",
            "forecast_operation_attempts",
            "reserve_runs",
            "reserve_opportunity_evaluations",
            "forecast_accuracy_rollups",
            "forecast_maintenance_runs",
            "shadow_decision_runs",
            "shadow_decision_candidates",
            "shadow_decision_outcomes",
        }
        if not required_tables.issubset(repository.table_counts().__dict__):
            raise ConfigurationError("Database application-readiness check failed")
    finally:
        repository.close()
    with client_factory(
        ha_url, ha_token, timeout_seconds=request_timeout_seconds
    ) as client:
        client.check_api()
        states = client.get_states(entity_ids.REQUIRED_ENTITY_IDS)
    missing = sorted(set(entity_ids.REQUIRED_ENTITY_IDS) - set(states))
    if missing:
        raise ConfigurationError(
            "Required Home Assistant entities are unavailable: " + ", ".join(missing)
        )


def _confirmation_input(
    packet: dict, decision_id: int, slot: datetime, created: datetime
) -> str | None:
    """Freeze original inputs, including missing station power at the start edge."""
    try:
        current = packet.get("review", packet)
        obs = current["observation"]
        origin = packet.get("review", packet["decision"])
        if (
            packet["decision"]["id"] != decision_id
            or aware_datetime(origin["created_at_utc"]) != created
            or aware_datetime(obs["slot_utc"]) != slot
            or not slot <= aware_datetime(obs["observed_at_utc"]) <= created
            or created >= slot + timedelta(minutes=5)
            or obs.get("telemetry_is_healthy") is not True
            or obs.get("reprocessed_at_utc") is not None
        ):
            return None
        return json.dumps(packet, default=lambda dt: dt.isoformat(), allow_nan=False)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


@dataclass
class AppHealth:
    """Thread-safe, non-secret collector heartbeat exposed to Supervisor."""

    max_observation_age_seconds: int
    grid_power_sign: str = "unknown"
    battery_power_sign: str = "unknown"
    sign_convention_confidence: str = "unconfirmed"
    sign_convention_supporting_samples: int = 0
    balance_tolerance_w: float = 250.0
    version: str = APP_VERSION
    database: str = "healthy"
    home_assistant: str = "healthy"
    collector: str = "healthy"
    context_collection: dict[str, Any] = field(
        default_factory=lambda: {"status": "disabled"}
    )
    weather_collection: dict[str, Any] = field(
        default_factory=lambda: {"status": "disabled"}
    )
    dashboard: str = "healthy"
    forecast_scheduler: str = "disabled"
    reserve_scheduler: str = "disabled"
    calibration_rollups: str = "unknown"
    rollup_backfill_status: dict[str, Any] = field(default_factory=dict)
    calibration_status: str = "insufficient_data"
    reserve_empirical_confidence: str = "unavailable"
    solar_diagnostics: str = "optional"
    invalid_household_demand: str = "none_current"
    shadow_decisioning: str = "disabled"
    last_shadow_decision_utc: datetime | None = None
    last_shadow_decision_status: str | None = None
    shadow_outcome_scoring: str = "disabled"
    last_outcome_score_utc: datetime | None = None
    last_forecast_success_utc: datetime | None = None
    last_reserve_success_utc: datetime | None = None
    next_forecast_run_utc: datetime | None = None
    last_successful_collection_utc: datetime | None = None
    last_slot_utc: datetime | None = None
    _started_at_utc: datetime = field(default_factory=lambda: datetime.now(UTC))
    _database_failures: int = 0
    _home_assistant_failures: int = 0
    _forecast_failures: int = 0
    _reserve_failures: int = 0
    _shadow_failures: int = 0
    _outcome_failures: int = 0
    _headroom_review: tuple[int, datetime, dict[str, Any]] | None = field(
        default=None, init=False, repr=False
    )
    _headroom_power: dict[str, Any] = field(
        default_factory=dict, init=False, repr=False
    )
    _headroom_consumer: Callable[[dict[str, Any]], None] | None = field(
        default=None, init=False, repr=False
    )
    _charger_provider: Callable[[datetime], dict[str, Any]] | None = field(
        default=None, init=False, repr=False
    )
    _confirmation_packet: str | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record_success(self, observation: Any) -> None:
        with self._lock:
            self._confirmation_packet = None
            self.database = "healthy"
            self.home_assistant = "healthy"
            self.collector = "healthy"
            self._database_failures = 0
            self._home_assistant_failures = 0
            self.last_successful_collection_utc = datetime.now(UTC)
            self.last_slot_utc = observation.slot_utc.astimezone(UTC)
            self.invalid_household_demand = (
                "current_invalid"
                if getattr(observation, "baseline_exclusion_reason", None)
                == INVALID_NEGATIVE_HOUSEHOLD_DEMAND
                else "none_current"
            )

    def record_context(self, result: dict[str, Any]) -> None:
        from energy_optimizer.timestamps import json_safe

        with self._lock:
            previous = self.context_collection
            current = json_safe(result)
            for key in ("last_useful_receipt_utc", "weather_snapshot_id"):
                if current.get(key) is None and previous.get(key) is not None:
                    current[key] = previous[key]
            if result.get("weather_snapshot_id"):
                current["last_weather_coverage"] = current.get("diagnostic", {}).get(
                    "weather"
                )
            elif previous.get("last_weather_coverage"):
                current["last_weather_coverage"] = previous["last_weather_coverage"]
            self.context_collection = current

    def record_weather(self, result: dict[str, Any]) -> None:
        from energy_optimizer.timestamps import json_safe

        with self._lock:
            self.weather_collection = json_safe(result)

    def weather_collection_allowed(self, now: datetime) -> bool:
        """Defer near collector boundaries or when the collector has not succeeded."""
        with self._lock:
            latest = self.last_successful_collection_utc
            phase = now.timestamp() % 300
            return (
                latest is not None
                and self.collector == "healthy"
                and self.database == "healthy"
                and self.home_assistant == "healthy"
                and 0 <= (now - latest).total_seconds() < 240
                and 20 <= phase < 210
            )

    def record_failure(self, component: str) -> None:
        with self._lock:
            self._confirmation_packet = None
            if component == "database":
                self._database_failures += 1
                if self._database_failures >= 3:
                    self.database = "unhealthy"
            elif component == "home_assistant":
                self._home_assistant_failures += 1
                if self._home_assistant_failures >= 3:
                    self.home_assistant = "unhealthy"

    def configure_forecast_scheduler(
        self, *, enabled: bool, next_run: datetime | None
    ) -> None:
        with self._lock:
            if not enabled:
                self.forecast_scheduler = "disabled"
                self.reserve_scheduler = "disabled"
            elif self.forecast_scheduler == "disabled":
                self.forecast_scheduler = "healthy"
                self.reserve_scheduler = "healthy"
            self.next_forecast_run_utc = (
                next_run.astimezone(UTC) if next_run is not None else None
            )

    def record_forecast_success(self, timestamp: datetime) -> None:
        with self._lock:
            self.forecast_scheduler = "healthy"
            self._forecast_failures = 0
            self.last_forecast_success_utc = timestamp.astimezone(UTC)

    def record_reserve_success(self, timestamp: datetime) -> None:
        with self._lock:
            self.reserve_scheduler = "healthy"
            self._reserve_failures = 0
            self.last_reserve_success_utc = timestamp.astimezone(UTC)

    def record_forecast_failure(self, *, reserve: bool) -> None:
        with self._lock:
            self._forecast_failures += 1
            self.forecast_scheduler = (
                "degraded" if self._forecast_failures >= 3 else "warning"
            )
            if reserve:
                self._reserve_failures += 1
                self.reserve_scheduler = (
                    "degraded" if self._reserve_failures >= 3 else "warning"
                )

    def record_calibration_rollup(
        self, *, successful: bool, progress: dict[str, Any] | None = None
    ) -> None:
        with self._lock:
            self.calibration_rollups = "healthy" if successful else "warning"
            if progress is not None:
                self.rollup_backfill_status = {
                    key: value
                    for key, value in progress.items()
                    if key != "remaining_local_dates"
                }

    def configure_shadow_decisioning(self, *, enabled: bool) -> None:
        with self._lock:
            self.shadow_decisioning = "healthy" if enabled else "disabled"
            self.shadow_outcome_scoring = "healthy" if enabled else "disabled"

    def record_headroom_power(
        self, slot_utc: datetime, state: HomeAssistantState | None
    ) -> None:
        """Retain only one station sample for the optional morning comparison."""
        reading = {}
        if state is not None and state.last_reported is not None:
            unit = state.attributes.get("unit_of_measurement")
            power = parse_number(state.state)
            if unit in ("W", "kW") and power is not None and power >= 0:
                reading = {
                    "slot_utc": slot_utc.astimezone(UTC),
                    "last_reported": state.last_reported,
                    "power": power,
                    "unit": unit,
                }
        with self._lock:
            self._headroom_power = reading

    def headroom_charger_reading(self, now: datetime) -> dict[str, Any]:
        """Use the guard's report time only for the same measured AC power."""
        now = now.astimezone(UTC)
        slot = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
        with self._lock:
            if self._headroom_power.get("slot_utc") != slot:
                return {}
            collected = self._headroom_power
            provider = self._charger_provider
        if provider is None:
            return collected.copy()
        try:
            sample = provider(now)
            reported = aware_datetime(sample["last_reported"]).astimezone(UTC)
            multipliers = {"W": 1, "kW": 1000}
            if (
                aware_datetime(sample["slot_utc"]) != slot
                or reported < collected["last_reported"]
                or not timedelta(0) <= now - reported <= timedelta(minutes=2)
                or type(sample["power"]) not in (int, float)
                or sample["power"] * multipliers[sample["unit"]]
                != collected["power"] * multipliers[collected["unit"]]
            ):
                return {}
        except (KeyError, TypeError, ValueError, OverflowError, OSError, RuntimeError):
            return {}
        with self._lock:
            if (
                collected is not self._headroom_power
                or provider is not self._charger_provider
            ):
                return {}
        return {**collected, "last_reported": reported}

    def set_headroom_consumer(
        self,
        consumer: Callable[[dict[str, Any]], None] | None,
        charger_reading: Callable[[datetime], dict[str, Any]] | None = None,
    ) -> None:
        """Attach a nonblocking sink for new reviews. Never replay stored advice."""
        with self._lock:
            self._headroom_consumer = consumer
            self._charger_provider = charger_reading if consumer is not None else None
            self._confirmation_packet = None

    def record_headroom_review(
        self,
        decision_id: int,
        timestamp: datetime,
        plan: dict[str, Any],
        *,
        confirmation_source: dict | None = None,
    ) -> None:
        """Keep a single advisory result in memory, outside Supervisor health."""
        timestamp = timestamp.astimezone(UTC)
        review = (decision_id, timestamp, plan)
        with self._lock:
            self._headroom_review = review
            self._confirmation_packet = None
            consumer = self._headroom_consumer
            allow_confirmation = self._charger_provider is not None
            slot = self.last_slot_utc
        if allow_confirmation and confirmation_source and slot is not None:
            packet = _confirmation_input(
                confirmation_source, decision_id, slot, timestamp
            )
            with self._lock:
                if (
                    self._headroom_review is review
                    and self._headroom_consumer is consumer
                    and self.last_slot_utc == slot
                ):
                    self._confirmation_packet = packet
        if consumer is not None:
            consumer(deepcopy(plan))

    def confirmed_ev_input(self, now: datetime) -> str | None:
        """Return a frozen in-memory input only during its originating slot."""
        with self._lock:
            if (
                self._confirmation_packet is None
                or self._headroom_review is None
                or self.collector != "healthy"
                or self.home_assistant != "healthy"
                or self.database != "healthy"
                or self.last_slot_utc is None
                or not self._headroom_review[1]
                <= now
                < self.last_slot_utc + timedelta(minutes=5)
            ):
                return None
            return self._confirmation_packet

    def latest_headroom_review(
        self, decision_id: int, *, now: datetime
    ) -> dict[str, Any] | None:
        """Only expose a matching decision during its current five-minute slot."""
        with self._lock:
            if self._headroom_review is None:
                return None
            parent, reviewed, plan = self._headroom_review
            if (
                parent != decision_id
                or reviewed > now
                or reviewed.timestamp() // 300 != now.timestamp() // 300
            ):
                return None
            return {**plan, "created_at_utc": _iso(reviewed)}

    def record_shadow_decision(
        self, *, timestamp: datetime, status: str, successful: bool
    ) -> None:
        with self._lock:
            self.last_shadow_decision_utc = timestamp.astimezone(UTC)
            self.last_shadow_decision_status = status
            if successful:
                self._shadow_failures = 0
                self.shadow_decisioning = (
                    "warning" if status == "blocked" else "healthy"
                )
            else:
                self._shadow_failures += 1
                self.shadow_decisioning = (
                    "degraded" if self._shadow_failures >= 3 else "warning"
                )

    def record_shadow_outcome_success(self, timestamp: datetime) -> None:
        with self._lock:
            self._outcome_failures = 0
            self.shadow_outcome_scoring = "healthy"
            self.last_outcome_score_utc = timestamp.astimezone(UTC)

    def record_shadow_outcome_failure(self) -> None:
        with self._lock:
            self._outcome_failures += 1
            self.shadow_outcome_scoring = (
                "degraded" if self._outcome_failures >= 3 else "warning"
            )

    def response(self, *, now: datetime | None = None) -> tuple[int, dict[str, Any]]:
        current = (now or datetime.now(UTC)).astimezone(UTC)
        with self._lock:
            reference = self.last_successful_collection_utc or self._started_at_utc
            age = (current - reference).total_seconds()
            stale = age > self.max_observation_age_seconds
            collector = "unhealthy" if stale else self.collector
            healthy = (
                self.database == "healthy"
                and self.home_assistant == "healthy"
                and collector == "healthy"
            )
            payload = {
                "status": "healthy" if healthy else "unhealthy",
                "database": self.database,
                "home_assistant": self.home_assistant,
                "collector": collector,
                "context_collection": self.context_collection,
                "weather_collection": self.weather_collection,
                "dashboard": self.dashboard,
                "forecast_scheduler": self.forecast_scheduler,
                "last_forecast_success_utc": _iso(self.last_forecast_success_utc),
                "forecast_age_seconds": (
                    round((current - self.last_forecast_success_utc).total_seconds(), 1)
                    if self.last_forecast_success_utc is not None
                    else None
                ),
                "next_forecast_run_utc": _iso(self.next_forecast_run_utc),
                "reserve_scheduler": self.reserve_scheduler,
                "calibration_rollups": self.calibration_rollups,
                "rollup_backfill_status": self.rollup_backfill_status,
                "calibration_status": self.calibration_status,
                "reserve_empirical_confidence": self.reserve_empirical_confidence,
                "solar_diagnostics": self.solar_diagnostics,
                "invalid_household_demand": self.invalid_household_demand,
                "last_reserve_success_utc": _iso(self.last_reserve_success_utc),
                "reserve_age_seconds": (
                    round((current - self.last_reserve_success_utc).total_seconds(), 1)
                    if self.last_reserve_success_utc is not None
                    else None
                ),
                "shadow_decisioning": self.shadow_decisioning,
                "last_shadow_decision_utc": _iso(self.last_shadow_decision_utc),
                "shadow_decision_age_seconds": (
                    round((current - self.last_shadow_decision_utc).total_seconds(), 1)
                    if self.last_shadow_decision_utc is not None
                    else None
                ),
                "last_shadow_decision_status": self.last_shadow_decision_status,
                "shadow_outcome_scoring": self.shadow_outcome_scoring,
                "last_outcome_score_utc": _iso(self.last_outcome_score_utc),
                "last_successful_collection_utc": _iso(
                    self.last_successful_collection_utc
                ),
                "last_slot_utc": _iso(self.last_slot_utc),
                "observation_age_seconds": (
                    round(age, 1)
                    if self.last_successful_collection_utc is not None
                    else None
                ),
                "version": self.version,
            }
        return (200 if healthy else 503), payload


def start_dashboard_server(
    health: AppHealth, *, database_url: str, port: int
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    """Start the one internal watchdog and Home Assistant Ingress server."""
    from energy_optimizer.dashboard_web import create_dashboard_server

    server = create_dashboard_server(
        health=health, database_url=database_url, port=port
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None
