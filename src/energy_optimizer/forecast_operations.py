"""Bounded in-process forecast operations for the read-only Home Assistant App."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from energy_optimizer.charging import LOCAL, Ledger
from energy_optimizer.charging_shadow import charging_snapshot, evening_protection
from energy_optimizer.db.forecast_scoring import ScoringDiagnostics
from energy_optimizer.demand_forecast import forecast_household_demand
from energy_optimizer.ev_audit import log_review
from energy_optimizer.forecast_alignment import (
    FULL_FIVE_MINUTE_ALIGNMENT,
    operational_forecast_window,
)
from energy_optimizer.forecast_calibration import (
    CURRENT_FORECAST_MODEL_VERSION,
    HORIZON_NAMES,
    PROFILE_VERSION,
    CalibrationIdentity,
    calculate_forecast_calibration_from_rollups,
)
from energy_optimizer.forecast_retention import run_forecast_retention
from energy_optimizer.forecast_rollups import (
    forecast_rollup_backfill_status,
    refresh_forecast_accuracy_rollups,
)
from energy_optimizer.models import CollectorConfig, ForecastPoint, ForecastRun
from energy_optimizer.reserve import estimate_battery_reserve
from energy_optimizer.shadow_decisioning import (
    OUTCOME_SCORING_VERSION,
    CalibrationGate,
    ShadowDecisionConfig,
    evaluate_shadow_decision,
    score_shadow_outcome,
)
from energy_optimizer.solar_headroom import recent_power_window
from energy_optimizer.solar_headroom_replay import (
    VehicleChargeTarget,
    headroom_snapshot,
    replay_headroom,
    with_solar_headroom,
)
from energy_optimizer.timestamps import aware_datetime

LOGGER = logging.getLogger(__name__)
FORECAST_MODEL_VERSION = CURRENT_FORECAST_MODEL_VERSION
RESERVE_MODEL_VERSION = "reserve-estimator-v1"


def _morning_power_history(
    repository, created: datetime, timezone_name: str
) -> list[dict]:
    """Six completed, indexed slots for the optional advisory comparison only."""
    start, end = recent_power_window(created)
    local = created.astimezone(ZoneInfo(timezone_name))
    if local.hour >= 9 or start < local.replace(
        hour=5, minute=0, second=0, microsecond=0
    ):
        return []
    return repository.dashboard_observation_rows_read_only(
        start=start,
        end=end,
        columns=(
            "slot_utc",
            "observed_at_utc",
            "telemetry_is_healthy",
            "reprocessed_at_utc",
            "pv_power_w",
            "house_consumption_w",
        ),
        limit=7,
    )


@dataclass(frozen=True)
class ForecastOperationsConfig:
    enabled: bool = False
    interval_minutes: int = 30
    horizon_hours: int = 24
    alignment_minutes: int = 30
    scoring_delay_minutes: int = 10
    max_runtime_seconds: int = 120
    reserve_snapshot_enabled: bool = True
    timezone: str = "Australia/Brisbane"
    collector_grace_seconds: int = 20
    solar_headroom_enabled: bool = False
    solar_headroom_charger_kw: float = 0
    solar_headroom_ev_only: bool = True
    vehicle_target: VehicleChargeTarget | None = None
    charging_advice_enabled: bool = False

    def __post_init__(self) -> None:
        if not 15 <= self.interval_minutes <= 1440:
            raise ValueError("forecast interval must be 15-1440 minutes")
        if not 1 <= self.horizon_hours <= 168:
            raise ValueError("forecast horizon must be 1-168 hours")
        if self.alignment_minutes not in {5, 10, 15, 20, 30, 60}:
            raise ValueError("forecast alignment must divide an hour")
        if 60 % self.alignment_minutes:
            raise ValueError("forecast alignment must divide an hour")
        if self.interval_minutes % self.alignment_minutes:
            raise ValueError("forecast interval must be a multiple of alignment")
        if not 0 <= self.scoring_delay_minutes <= 1440:
            raise ValueError("forecast scoring delay must be 0-1440 minutes")
        if not 30 <= self.max_runtime_seconds <= 900:
            raise ValueError("forecast runtime must be 30-900 seconds")


def next_aligned_boundary(
    now: datetime, *, timezone_name: str, alignment_minutes: int
) -> datetime:
    """Return the next strict local wall-clock boundary, represented in UTC."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("scheduler time must be timezone-aware")
    local = now.astimezone(ZoneInfo(timezone_name)).replace(second=0, microsecond=0)
    minutes = local.hour * 60 + local.minute
    next_minutes = ((minutes // alignment_minutes) + 1) * alignment_minutes
    day_offset, minute_of_day = divmod(next_minutes, 24 * 60)
    boundary = local.replace(hour=0, minute=0) + timedelta(
        days=day_offset, minutes=minute_of_day
    )
    return boundary.astimezone(UTC)


class ForecastCoordinator:
    """One cooperative scheduling thread; no workers, processes, or HA writes."""

    def __init__(
        self,
        *,
        repository_factory: Callable[[], Any],
        collector_config: CollectorConfig,
        operations_config: ForecastOperationsConfig,
        health: Any,
        shadow_config: ShadowDecisionConfig | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        weather: Any | None = None,
        ev_validator: Any | None = None,
        household_shadow_repository: Callable[[], Any] | None = None,
    ) -> None:
        self.repository_factory = repository_factory
        self.collector_config = collector_config
        self.config = operations_config
        self.health = health
        self.shadow_config = shadow_config or ShadowDecisionConfig()
        self.clock = clock
        self.monotonic = monotonic
        self.ev_validator = ev_validator
        self.household_shadow_repository = household_shadow_repository
        self.weather = weather
        self._active = threading.Lock()
        self._stop_requested: Callable[[], bool] = lambda: False
        self._headroom_source: dict | None = None
        self._charging_source: tuple[datetime, dict] | None = None
        self._charging_ledger: Ledger | None = None
        self._evening_checked: date | None = None
        self._evening_veto: datetime | None = None

    @property
    def _charging_enabled(self) -> bool:
        return (
            self._headroom_enabled
            and self.config.charging_advice_enabled
            and self.config.solar_headroom_ev_only
            and self.config.timezone == LOCAL.key
            and not self.shadow_config.allow_non_hold_recommendations
        )

    def _charging_advice(
        self, now: datetime, obs: dict, forecast: dict
    ) -> tuple[dict | None, Ledger | None]:
        """No control sink. Only a saved parent can advance the simulated budget."""
        try:
            return charging_snapshot(
                observation=obs,
                forecast=forecast,
                created_at=now,
                ledger=self._charging_ledger,
                vehicle_target=self.config.vehicle_target,
            )
        except Exception as exc:
            LOGGER.warning("Charging comparison unavailable (%s)", type(exc).__name__)
            return None, self._charging_ledger

    def _protect_morning(self, plan: dict, now: datetime) -> dict:
        """Carry only a veto through to the station, never a charging suggestion."""
        ledger = self._charging_ledger
        if (
            self._charging_enabled
            and plan.get("action") == "CHARGE_EV"
            and (
                (self._evening_veto is not None and now < self._evening_veto)
                or (
                    ledger is not None
                    and ledger.protect_until_utc is not None
                    and now < ledger.protect_until_utc
                )
            )
            and 4 <= now.astimezone(LOCAL).hour < 7
        ):
            return {**plan, "two_low_solar_days": True}
        return plan

    def _restore_evening(self, repository, now: datetime) -> None:
        local = now.astimezone(LOCAL)
        if not 4 <= local.hour < 7 or self._evening_checked == local.date():
            return
        prior = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            seconds=1
        )
        try:
            row = repository.observation_as_of_read_only(prior.astimezone(UTC))
            self._evening_veto = evening_protection(row, now)
            self._evening_checked = local.date()
        except Exception as exc:
            LOGGER.warning("Evening solar check unavailable (%s)", type(exc).__name__)

    def _review_charging(self, now: datetime) -> None:
        source = self._charging_source
        if source is None or not self._charging_enabled:
            return
        issued, forecast = source
        first = issued.replace(minute=issued.minute // 5 * 5, second=0, microsecond=0)
        if not (
            first + timedelta(minutes=5) <= now < first + timedelta(minutes=30)
            and 9 <= now.astimezone(LOCAL).hour < 16
        ):
            return
        try:
            if not self.health.weather_collection_allowed(now):
                return
            repository = self.repository_factory()
            try:
                obs = repository.observation_as_of_read_only(now)
            finally:
                repository.close()
            summary, updated = self._charging_advice(now, obs, forecast)
            if summary is not None:
                self._charging_ledger = updated
                LOGGER.info(
                    "Charging comparison action=%s no_command_issued=true",
                    summary["action"],
                )
        except Exception as exc:
            LOGGER.warning("Charging review unavailable (%s)", type(exc).__name__)

    @property
    def _headroom_enabled(self) -> bool:
        return (
            self.config.enabled
            and self.config.solar_headroom_enabled
            and self.config.reserve_snapshot_enabled
            and self.shadow_config.enabled
        )

    def run(self, stop_event: threading.Event) -> None:
        self._stop_requested = stop_event.is_set
        if (
            self._headroom_enabled
            or self.ev_validator is not None
            or (self.weather is not None and self.weather.enabled)
        ):
            self._run_with_weather(stop_event)
            return
        if not self.config.enabled:
            self.health.configure_forecast_scheduler(enabled=False, next_run=None)
            if hasattr(self.health, "configure_shadow_decisioning"):
                self.health.configure_shadow_decisioning(enabled=False)
            return
        if hasattr(self.health, "configure_shadow_decisioning"):
            self.health.configure_shadow_decisioning(enabled=self.shadow_config.enabled)
        self._recover_forecast_operations()
        while not stop_event.is_set():
            boundary = next_aligned_boundary(
                self.clock(),
                timezone_name=self.config.timezone,
                alignment_minutes=self.config.interval_minutes,
            )
            self.health.configure_forecast_scheduler(enabled=True, next_run=boundary)
            wake_at = boundary + timedelta(seconds=self.config.collector_grace_seconds)
            delay = max((wake_at - self.clock().astimezone(UTC)).total_seconds(), 0)
            if stop_event.wait(delay):
                break
            self._run_guarded_boundary(boundary)

    def _recover_forecast_operations(self) -> None:
        recovered_at = self.clock().astimezone(UTC)
        try:
            repository = self.repository_factory()
            try:
                repository.recover_stale_forecast_operations(
                    before=recovered_at
                    - timedelta(seconds=self.config.max_runtime_seconds),
                    recovered_at=recovered_at,
                )
            finally:
                repository.close()
        except Exception:
            self.health.record_forecast_failure(
                reserve=self.config.reserve_snapshot_enabled
            )
            LOGGER.error("Forecast recovery audit failed; next boundary will retry")

    def _run_guarded_boundary(self, boundary: datetime) -> None:
        # A failed or skipped new forecast must never extend the preceding one.
        self._headroom_source = None
        self._charging_source = None
        try:
            self.run_boundary(boundary)
        except Exception:
            self.health.record_forecast_failure(
                reserve=self.config.reserve_snapshot_enabled
            )
            LOGGER.error("Forecast boundary failed; details withheld")

    def _next_headroom_slot(self, now: datetime) -> datetime | None:
        """Use only the saved parent, never issue a catch-up decision."""
        if self._headroom_source is None and self._charging_source is None:
            return None
        slot = next_aligned_boundary(
            now, timezone_name=self.config.timezone, alignment_minutes=5
        )
        if self._charging_source is not None and 9 <= slot.astimezone(LOCAL).hour < 16:
            issued, _ = self._charging_source
            first = issued.replace(
                minute=issued.minute // 5 * 5, second=0, microsecond=0
            )
            if self._charging_enabled and first < slot < first + timedelta(minutes=30):
                return slot
        if self._headroom_source is None:
            return None
        issued = self._headroom_source["decision"]["created_at_utc"]
        first = issued.replace(minute=issued.minute // 5 * 5, second=0, microsecond=0)
        if (
            slot >= first + timedelta(minutes=30)
            or slot.astimezone(ZoneInfo(self.config.timezone)).hour >= 9
        ):
            self._headroom_source = None
            return None
        return slot

    def _charger_reading(self, now: datetime) -> dict | None:
        if not self.collector_config.ev_chart_charger_prefix:
            return None
        return self.health.headroom_charger_reading(now)

    def review_confirmed_ev(self, now: datetime, evidence: dict) -> dict:
        """Recheck an existing collector packet after the guard confirms charging."""
        if (
            not self._headroom_enabled
            or not self.config.solar_headroom_ev_only
            or not evidence
        ):
            return {}
        try:
            now = aware_datetime(now).astimezone(UTC)
            packet = self.health.confirmed_ev_input(now)
            if packet is None:
                log_review(
                    "confirmation",
                    now,
                    None,
                    {"action": "SKIPPED", "blockers": ["confirmation_unavailable"]},
                )
                return {}
            source = json.loads(packet)
            parent = source["decision"]["id"]
            plan = replay_headroom(
                source,
                charger_kw=self.config.solar_headroom_charger_kw,
                ev_only=True,
                vehicle_target=self.config.vehicle_target,
                timezone_name=self.config.timezone,
                confirmed_ev=evidence,
                confirmed_at=now,
            )
            if (
                plan.get("action") == "CHARGE_EV"
                and plan.get("blockers") == []
                and plan.get("next_ev_ac_kwh", 0) > 0
                and plan.get("next_export_kwh") == 0
                and self.health.confirmed_ev_input(now) is packet
            ):
                plan = self._protect_morning(plan, now)
                log_review("confirmation", now, parent, plan)
                return plan
            log_review(
                "confirmation",
                now,
                parent,
                {
                    **plan,
                    "action": "HOLD",
                    "blockers": plan.get("blockers") or ["no_confirmed_extension"],
                },
            )
        except (TypeError, ValueError, KeyError, OverflowError):
            log_review(
                "confirmation",
                now,
                None,
                {"action": "ERROR", "blockers": ["confirmation_invalid"]},
            )
            return {}
        return {}

    def _review_headroom(self, now: datetime) -> None:
        """Use this slot's collector reading without producing another forecast."""
        source = self._headroom_source
        if source is None:
            return
        parent = source["decision"]["id"]
        try:
            if not self.health.weather_collection_allowed(now):
                log_review(
                    "interim",
                    now,
                    parent,
                    {"action": "SKIPPED", "blockers": ["collector_priority"]},
                )
                return
            repository = self.repository_factory()
            try:
                review = {
                    "created_at_utc": now,
                    "observation": repository.observation_as_of_read_only(now),
                    "recent_observations": _morning_power_history(
                        repository, now, self.config.timezone
                    ),
                }
            finally:
                repository.close()
            reading = self._charger_reading(now)
            if reading is not None:
                review["charger_reading"] = reading
            packet = {**source, "review": review}
            plan = replay_headroom(
                packet,
                charger_kw=self.config.solar_headroom_charger_kw,
                ev_only=self.config.solar_headroom_ev_only,
                vehicle_target=self.config.vehicle_target,
                timezone_name=self.config.timezone,
            )
            plan = self._protect_morning(plan, now)
            self.health.record_headroom_review(
                parent, now, plan, confirmation_source=packet
            )
        except Exception as exc:
            LOGGER.warning("Optional solar review unavailable (%s)", type(exc).__name__)
            log_review(
                "interim",
                now,
                parent,
                {"action": "ERROR", "blockers": ["review_unavailable"]},
            )
        else:
            log_review("interim", now, parent, plan)

    def _run_with_weather(self, stop_event: threading.Event) -> None:
        """Same worker, independent due times; core forecast work always goes first."""
        if hasattr(self.health, "configure_shadow_decisioning"):
            self.health.configure_shadow_decisioning(
                enabled=self.config.enabled and self.shadow_config.enabled
            )
        if self.config.enabled:
            self._recover_forecast_operations()
        grace = timedelta(seconds=self.config.collector_grace_seconds)
        now = self.clock().astimezone(UTC)
        forecast_due = (
            next_aligned_boundary(
                now,
                timezone_name=self.config.timezone,
                alignment_minutes=self.config.interval_minutes,
            )
            + grace
            if self.config.enabled
            else None
        )
        # Inspect durable work promptly after restart. claim_page enforces slots;
        # collector readiness/phase guards still prevent an early provider call.
        validator_due = now if self.ev_validator is not None else None
        weather_due = now if self.weather is not None and self.weather.enabled else None
        review_due = None
        self.health.configure_forecast_scheduler(
            enabled=self.config.enabled,
            next_run=forecast_due - grace if forecast_due else None,
        )
        while not stop_event.is_set():
            wake = min(
                d
                for d in (forecast_due, weather_due, validator_due, review_due)
                if d is not None
            )
            if stop_event.wait(
                max(0, (wake - self.clock().astimezone(UTC)).total_seconds())
            ):
                return
            now = self.clock().astimezone(UTC)
            if forecast_due is not None and now >= forecast_due:
                self._run_guarded_boundary(forecast_due - grace)
                now = self.clock().astimezone(UTC)
                forecast_due = (
                    next_aligned_boundary(
                        now,
                        timezone_name=self.config.timezone,
                        alignment_minutes=self.config.interval_minutes,
                    )
                    + grace
                )
                self.health.configure_forecast_scheduler(
                    enabled=True, next_run=forecast_due - grace
                )
                slot = self._next_headroom_slot(now)
                review_due = slot + grace if slot else None
            if stop_event.is_set():
                return
            if review_due is not None and now >= review_due:
                if (
                    self._charging_source is not None
                    and now.astimezone(LOCAL).hour >= 9
                ):
                    self._review_charging(now)
                else:
                    self._review_headroom(now)
                now = self.clock().astimezone(UTC)
                slot = self._next_headroom_slot(now)
                review_due = slot + grace if slot else None
                if stop_event.is_set():
                    return
            if weather_due is not None and now >= weather_due:
                weather_result = {}
                try:
                    weather_result = (
                        self.weather.step(
                            now,
                            collector_idle=self.health.weather_collection_allowed(now),
                        )
                        or {}
                    )
                except Exception:
                    LOGGER.error("Optional weather step failed; details withheld")
                    self.health.record_weather({"status": "unavailable"})
                now = self.clock().astimezone(UTC)
                weather_due = (
                    now + timedelta(seconds=5)
                    if weather_result.get("status") == "deferred_to_collector"
                    else (
                        now + timedelta(seconds=1)
                        if self.weather.active
                        else next_aligned_boundary(
                            now, timezone_name="UTC", alignment_minutes=10
                        )
                        + grace
                    )
                )

            now = self.clock().astimezone(UTC)
            if (
                validator_due is not None
                and now >= validator_due
                and not stop_event.is_set()
            ):
                if self.health.weather_collection_allowed(now) and (
                    forecast_due is None or forecast_due - now > timedelta(seconds=30)
                ):
                    try:
                        self.ev_validator.step(now)
                    except Exception as exc:
                        LOGGER.warning(
                            "EV validation deferred (%s)", type(exc).__name__
                        )
                    validator_due = (
                        next_aligned_boundary(
                            now, timezone_name="UTC", alignment_minutes=5
                        )
                        + grace
                    )
                else:
                    validator_due = now + timedelta(seconds=15)

    def run_boundary(self, scheduled_for: datetime) -> bool:
        """Claim and execute one boundary; return false for duplicate/overlap."""
        started_at = self.clock().astimezone(UTC)
        repository = self.repository_factory()
        attempt_id: int | None = None
        if not self._active.acquire(blocking=False):
            try:
                attempt_id = repository.claim_forecast_operation(
                    scheduled_for=scheduled_for, started_at=started_at
                )
                if attempt_id is not None:
                    repository.finish_forecast_operation(
                        attempt_id,
                        status="skipped",
                        finished_at=started_at,
                        duration_seconds=0,
                        failure_summary="Prior forecast operation still active",
                    )
            finally:
                repository.close()
            return False
        scoring_diagnostics = ScoringDiagnostics()
        started_monotonic = self.monotonic()
        durable_lock: Any = None
        phase = "claim"
        forecast_run_id: int | None = None
        forecast_point_count = 0
        try:
            durable_lock = repository.try_forecast_operation_lock()
            if durable_lock is False:
                attempt_id = repository.claim_forecast_operation(
                    scheduled_for=scheduled_for, started_at=started_at
                )
                if attempt_id is not None:
                    repository.finish_forecast_operation(
                        attempt_id,
                        status="skipped",
                        finished_at=started_at,
                        duration_seconds=0,
                        failure_summary="Another forecast operation holds the lock",
                    )
                return False
            attempt_id = repository.claim_forecast_operation(
                scheduled_for=scheduled_for, started_at=started_at
            )
            if attempt_id is None:
                return False
            phase = "build_forecast"
            from energy_optimizer.climate_shadow import issue_forecast

            profile = self._build_forecast(repository, started_at)
            forecast_run = issue_forecast(profile, self.household_shadow_repository)
            phase = "save_forecast"
            forecast_run_id = repository.save_forecast_run(forecast_run)
            forecast_point_count = len(forecast_run.points)
            self._check_deadline(started_monotonic)
            phase = "score_forecast_points"
            scoring_started = self.monotonic()
            scored = repository.score_completed_forecast_points(
                now=started_at,
                delay_minutes=self.config.scoring_delay_minutes,
                diagnostics=scoring_diagnostics,
                runtime_guard=lambda: self._check_deadline(started_monotonic),
            )
            scoring_duration = self.monotonic() - scoring_started
            self._check_deadline(started_monotonic)
            rollup_result: dict[str, Any] | None = None
            rollup_status: dict[str, Any] | None = None
            try:
                phase = "refresh_rollups"
                local_today = started_at.astimezone(
                    ZoneInfo(self.config.timezone)
                ).date()
                window_start = local_today - timedelta(
                    days=self.collector_config.calibration_window_days
                )
                rollup_status = forecast_rollup_backfill_status(
                    repository,
                    forecast_type="baseline_household_load",
                    model_version=FORECAST_MODEL_VERSION,
                    alignment_version_name=FULL_FIVE_MINUTE_ALIGNMENT,
                    training_policy=self.collector_config.demand_training_policy,
                    window_start=window_start,
                    window_end=local_today,
                    timezone_name=self.config.timezone,
                )
                if (
                    rollup_status["detail_query_truncated"]
                    or rollup_status["rollup_query_truncated"]
                ):
                    raise RuntimeError("calibration rollup inventory truncated")
                missing_dates = rollup_status["remaining_local_dates"][:2]
                refresh_dates = list(missing_dates)
                yesterday = local_today - timedelta(days=1)
                if yesterday >= window_start and yesterday not in refresh_dates:
                    refresh_dates.append(yesterday)
                rollup_result = refresh_forecast_accuracy_rollups(
                    repository,
                    local_dates=refresh_dates,
                    timezone_name=self.config.timezone,
                    complete_day_coverage_percent=(
                        self.collector_config.calibration_complete_day_coverage_percent
                    ),
                    now=started_at,
                )
                rollup_status = forecast_rollup_backfill_status(
                    repository,
                    forecast_type="baseline_household_load",
                    model_version=FORECAST_MODEL_VERSION,
                    alignment_version_name=FULL_FIVE_MINUTE_ALIGNMENT,
                    training_policy=self.collector_config.demand_training_policy,
                    window_start=window_start,
                    window_end=local_today,
                    timezone_name=self.config.timezone,
                )
                rollup_result["backfill"] = {
                    key: value
                    for key, value in rollup_status.items()
                    if key != "remaining_local_dates"
                }
                LOGGER.info(
                    "Calibration rollup refresh succeeded dates=%s rollups=%s "
                    "identity=%s/%s/%s/%s",
                    rollup_result["dates_rebuilt"],
                    rollup_result["rollups_rebuilt"],
                    "baseline_household_load",
                    FORECAST_MODEL_VERSION,
                    FULL_FIVE_MINUTE_ALIGNMENT,
                    self.collector_config.demand_training_policy,
                )
                if hasattr(self.health, "record_calibration_rollup"):
                    self.health.record_calibration_rollup(
                        successful=True, progress=rollup_status
                    )
            except Exception as exc:
                # Analytical maintenance must never stop collection/forecasting.
                LOGGER.warning(
                    "Calibration rollup refresh failed: %s", _safe_failure(exc)
                )
                if hasattr(self.health, "record_calibration_rollup"):
                    self.health.record_calibration_rollup(
                        successful=False,
                        progress={
                            "rollup_backfill_status": "warning",
                            "last_failure": _safe_failure(exc),
                        },
                    )
            reserve_run_id = None
            if self.config.reserve_snapshot_enabled:
                phase = "estimate_reserve"
                estimate = estimate_battery_reserve(
                    repository,
                    self.collector_config,
                    now=started_at,
                    source="history",
                    as_of=started_at,
                    scheduled_w=(
                        {
                            p.period_start_utc: p.expected_value
                            for p in forecast_run.points
                        }
                        if forecast_run.model_version == FORECAST_MODEL_VERSION
                        else None
                    ),
                )
                estimate.operational_context["linked_forecast_reconciliation"] = (
                    build_reserve_forecast_reconciliation(estimate, forecast_run)
                )
                phase = "save_reserve"
                reserve_run_id = repository.save_reserve_run(
                    estimate,
                    forecast_run_id=forecast_run_id,
                    model_version=RESERVE_MODEL_VERSION,
                )
                self.health.record_reserve_success(started_at)
            self._check_deadline(started_monotonic)
            decision_run_id = None
            outcome_count = 0
            if self.shadow_config.enabled and reserve_run_id is not None:
                phase = "shadow_decision"
                decision_started = self.monotonic()
                try:
                    forecast_snapshot = repository.forecast_run(forecast_run_id)
                    reserve_snapshot = repository.reserve_audit_read_only(
                        reserve_run_id
                    )
                    observation_snapshot = repository.observation_as_of_read_only(
                        started_at
                    )
                    calibration_gate = _decision_calibration_gate(
                        repository,
                        forecast_snapshot=forecast_snapshot,
                        rollup_status=rollup_status,
                        collector_config=self.collector_config,
                        timezone_name=self.config.timezone,
                        now=started_at,
                    )
                    result = evaluate_shadow_decision(
                        decision_boundary_utc=scheduled_for,
                        created_at_utc=started_at,
                        observation=observation_snapshot,
                        forecast_run=forecast_snapshot,
                        reserve_run=reserve_snapshot,
                        calibration=calibration_gate,
                        collector_config=self.collector_config,
                        config=self.shadow_config,
                    )
                    if self.config.solar_headroom_enabled:
                        charger_reading = self._charger_reading(started_at)
                        recent_observations = _morning_power_history(
                            repository, started_at, self.config.timezone
                        )
                        result = with_solar_headroom(
                            result,
                            charger_reading=charger_reading,
                            recent_observations=recent_observations,
                            observation=observation_snapshot,
                            forecast=forecast_snapshot,
                            reserve=reserve_snapshot,
                            charger_kw=self.config.solar_headroom_charger_kw,
                            ev_only=self.config.solar_headroom_ev_only,
                            vehicle_target=self.config.vehicle_target,
                            timezone_name=self.config.timezone,
                        )
                    advice = None
                    if (
                        self._charging_enabled
                        and observation_snapshot
                        and forecast_snapshot
                    ):
                        advice, proposed_ledger = self._charging_advice(
                            started_at, observation_snapshot, forecast_snapshot
                        )
                        if advice is not None:
                            result = replace(
                                result,
                                explanation={
                                    **result.explanation,
                                    "charging_advice": advice,
                                },
                            )
                    if (
                        self.monotonic() - decision_started
                        > self.shadow_config.max_runtime_seconds
                    ):
                        raise TimeoutError("Shadow decision runtime exceeded")
                    decision_run_id = repository.save_shadow_decision(
                        result,
                        forecast_run_id=forecast_run_id,
                        reserve_run_id=reserve_run_id,
                        shadow_enabled=True,
                        non_hold_enabled=(
                            self.shadow_config.allow_non_hold_recommendations
                        ),
                    )
                    if decision_run_id is not None and advice is not None:
                        self._charging_ledger = proposed_ledger
                        if 9 <= started_at.astimezone(LOCAL).hour < 16:
                            self._charging_source = (started_at, forecast_snapshot)
                        LOGGER.info(
                            "Charging comparison saved action=%s "
                            "no_command_issued=true",
                            advice["action"],
                        )
                    if hasattr(self.health, "record_shadow_decision"):
                        self.health.record_shadow_decision(
                            timestamp=started_at,
                            status=result.status,
                            successful=decision_run_id is not None,
                        )
                    LOGGER.info(
                        "Shadow decision boundary=%s action=%s candidates=%s "
                        "no_command_issued=true expected_gross_value_aud=%s",
                        scheduled_for.isoformat(),
                        result.selected_action,
                        len(result.candidates),
                        (
                            result.selected_candidate.gross_incremental_value_aud
                            if result.selected_candidate
                            else None
                        ),
                    )
                except Exception as exc:
                    if hasattr(self.health, "record_shadow_decision"):
                        self.health.record_shadow_decision(
                            timestamp=started_at,
                            status="exception",
                            successful=False,
                        )
                    LOGGER.warning(
                        "Shadow decision failed; forecast and collection remain "
                        "active: %s",
                        _safe_failure(exc),
                    )
                try:
                    outcome_count = self._score_shadow_outcomes(
                        repository, now=started_at, started=started_monotonic
                    )
                    if outcome_count and hasattr(
                        self.health, "record_shadow_outcome_success"
                    ):
                        self.health.record_shadow_outcome_success(started_at)
                except Exception as exc:
                    if hasattr(self.health, "record_shadow_outcome_failure"):
                        self.health.record_shadow_outcome_failure()
                    LOGGER.warning(
                        "Shadow outcome scoring failed; collection remains active: %s",
                        _safe_failure(exc),
                    )
            elif self.shadow_config.enabled and hasattr(
                self.health, "record_shadow_decision"
            ):
                self.health.record_shadow_decision(
                    timestamp=started_at,
                    status="reserve_missing",
                    successful=False,
                )
            self._check_deadline(started_monotonic)
            phase = "finish_audit"
            finished = self.clock().astimezone(UTC)
            duration = self.monotonic() - started_monotonic
            repository.finish_forecast_operation(
                attempt_id,
                status="success",
                finished_at=finished,
                duration_seconds=duration,
                forecast_run_id=forecast_run_id,
                reserve_run_id=reserve_run_id,
                forecast_point_count=len(forecast_run.points),
                metadata={
                    "scored_point_count": scored,
                    "scoring_diagnostics": scoring_diagnostics.snapshot(),
                    "scoring_duration_seconds": scoring_duration,
                    "scoring_batch_limit": 2500,
                    "scoring_batch_saturated": scored == 2500,
                    "calibration_rollup": rollup_result,
                    "shadow_decision_run_id": decision_run_id,
                    "shadow_outcomes_scored": outcome_count,
                },
            )
            if self.household_shadow_repository is not None:
                from energy_optimizer.climate_shadow import record_profile

                shadow_repository = None
                try:
                    self._check_deadline(started_monotonic)
                    shadow_repository = self.household_shadow_repository()
                    record_profile(
                        shadow_repository, forecast_run, forecast_run_id, self.clock
                    )
                except Exception as exc:
                    LOGGER.warning(
                        "Household shadow unavailable (%s)", type(exc).__name__
                    )
                finally:
                    if shadow_repository is not None:
                        shadow_repository.close()
            if self.collector_config.arbitrage_capture_enabled:
                optional_repository = None
                try:
                    self._check_deadline(started_monotonic)
                    from energy_optimizer.arbitrage.capture import capture_forecast
                    from energy_optimizer.context_collection import (
                        open_bounded_context_repository,
                    )

                    optional_repository = open_bounded_context_repository(
                        repository.engine.url.render_as_string(hide_password=False)
                    )

                    capture_forecast(
                        optional_repository,
                        forecast=forecast_run,
                        forecast_id=forecast_run_id,
                        reserve_id=reserve_run_id,
                        operation_id=attempt_id,
                        ready_at=self.clock(),
                    )
                    from energy_optimizer.arbitrage.opportunity import save_opportunity

                    self._check_deadline(started_monotonic)
                    save_opportunity(
                        optional_repository,
                        profile_json=self.collector_config.arbitrage_research_profile_json,
                    )
                except Exception as exc:
                    LOGGER.warning(
                        "Optional arbitrage forecast capture failed (%s)",
                        type(exc).__name__,
                    )
                finally:
                    if optional_repository is not None:
                        optional_repository.close()
            repository.release_forecast_operation_lock(durable_lock)
            durable_lock = None
            if self.collector_config.retention_enabled:
                try:
                    retention = run_forecast_retention(
                        repository,
                        now=finished,
                        point_retention_days=(
                            self.collector_config.forecast_point_retention_days
                        ),
                        run_retention_days=(
                            self.collector_config.forecast_run_retention_days
                        ),
                        runtime_guard=lambda: self._check_deadline(started_monotonic),
                        should_stop=self._stop_requested,
                    )
                    LOGGER.info(
                        "Forecast retention status=%s points_deleted=%s",
                        retention["status"],
                        retention.get("points_deleted", 0),
                    )
                except Exception:
                    LOGGER.error(
                        "Forecast retention failed; forecast and collection remain "
                        "active"
                    )
            self.health.record_forecast_success(started_at)
            if (
                self._headroom_enabled
                and decision_run_id is not None
                and "solar_headroom" in result.explanation
            ):
                try:
                    source = headroom_snapshot(
                        result,
                        observation=observation_snapshot,
                        forecast=forecast_snapshot,
                        reserve=reserve_snapshot,
                    )
                    source["decision"]["id"] = decision_run_id
                    if self._charging_enabled:
                        self._restore_evening(repository, started_at)
                    source["recent_observations"] = recent_observations
                    if charger_reading is not None:
                        source["charger_reading"] = charger_reading
                    self._headroom_source = source
                    plan = self._protect_morning(
                        result.explanation["solar_headroom"], started_at
                    )
                    # The parent ID did not exist when its explanation was saved.
                    plan = {
                        **plan,
                        "provenance": {
                            **plan.get("provenance", {}),
                            "source_decision_run_id": decision_run_id,
                        },
                    }
                    self.health.record_headroom_review(
                        decision_run_id,
                        started_at,
                        plan,
                        confirmation_source=source,
                    )
                except Exception as exc:
                    LOGGER.warning(
                        "Optional solar review unavailable (%s)", type(exc).__name__
                    )
                    log_review(
                        "parent",
                        started_at,
                        decision_run_id,
                        {"action": "ERROR", "blockers": ["review_unavailable"]},
                    )
                else:
                    log_review("parent", started_at, decision_run_id, plan)
            return True
        except Exception as exc:
            finished = self.clock().astimezone(UTC)
            if attempt_id is not None:
                try:
                    repository.finish_forecast_operation(
                        attempt_id,
                        status="failed",
                        finished_at=finished,
                        duration_seconds=self.monotonic() - started_monotonic,
                        forecast_run_id=forecast_run_id,
                        forecast_point_count=forecast_point_count,
                        failure_summary=f"{_safe_failure(exc)}; phase={phase}",
                        metadata={
                            "scoring_diagnostics": scoring_diagnostics.snapshot()
                        },
                    )
                except Exception:
                    LOGGER.error("Forecast failure audit could not be stored")
            self.health.record_forecast_failure(
                reserve=self.config.reserve_snapshot_enabled
            )
            LOGGER.error("Forecast operation failed; details withheld")
            return False
        finally:
            repository.release_forecast_operation_lock(durable_lock)
            repository.close()
            self._active.release()

    def _build_forecast(self, repository: Any, created_at: datetime) -> ForecastRun:
        window = operational_forecast_window(
            created_at, horizon_hours=self.config.horizon_hours
        )
        local_start = window.start_utc.astimezone(ZoneInfo(self.config.timezone))
        local_end = window.end_utc.astimezone(ZoneInfo(self.config.timezone))
        rows = repository.reserve_history_rows_read_only(
            days=self.collector_config.reserve_history_days,
            now=created_at,
            as_of=created_at,
        )
        demand = forecast_household_demand(
            rows,
            start_local=local_start,
            end_local=local_end,
            minimum_samples=self.collector_config.load_profile_minimum_samples,
            fallback_kw=self.collector_config.conservative_fallback_household_load_kw,
            fallback_mode=self.collector_config.reserve_fallback_mode,
            fallback_band_powers_kw={
                "overnight": self.collector_config.reserve_fallback_overnight_kw,
                "morning": self.collector_config.reserve_fallback_morning_kw,
                "daytime": self.collector_config.reserve_fallback_daytime_kw,
                "evening": self.collector_config.reserve_fallback_evening_kw,
                "late_evening": self.collector_config.reserve_fallback_late_evening_kw,
            },
            recent_days=self.collector_config.reserve_recent_days,
            tier2_minimum_samples=self.collector_config.demand_tier2_minimum_samples,
            tier3_minimum_samples=self.collector_config.demand_tier3_minimum_samples,
            tier4_minimum_samples=self.collector_config.demand_tier4_minimum_samples,
            tier4_lookback_days=self.collector_config.demand_tier4_lookback_days,
            weekend_days=self.collector_config.demand_weekend_days,
            complete_period_fraction=self.collector_config.demand_complete_period_fraction,
            low_ceiling_complete_days=self.collector_config.demand_low_ceiling_complete_days,
            medium_low_ceiling_complete_days=(
                self.collector_config.demand_medium_low_ceiling_complete_days
            ),
            weak_tier_share_ceiling=(
                self.collector_config.demand_weak_tier_share_ceiling
            ),
            training_policy=self.collector_config.demand_training_policy,
        )
        points = [
            ForecastPoint(
                period_start_utc=slot.period_start_local.astimezone(UTC),
                period_end_utc=slot.period_end_local.astimezone(UTC),
                expected_value=slot.estimated_power_kw * 1000,
                unit="W",
                metadata={
                    "tier": slot.tier,
                    "sample_count": slot.sample_count,
                    "variability": slot.variability,
                    "source": slot.explanation,
                    "local_hour": slot.period_start_local.hour,
                    "day_type": (
                        "weekend"
                        if slot.period_start_local.weekday()
                        in self.collector_config.demand_weekend_days
                        else "weekday"
                    ),
                },
            )
            for slot in demand.slot_decisions
        ]
        return ForecastRun(
            created_at_utc=created_at,
            forecast_type="baseline_household_load",
            source="scheduled_forecast_operations",
            horizon_start_utc=local_start.astimezone(UTC),
            horizon_end_utc=local_end.astimezone(UTC),
            model_version=PROFILE_VERSION,
            metadata={
                "run_kind": "genuine_out_of_sample",
                "alignment_version": FULL_FIVE_MINUTE_ALIGNMENT,
                "training_policy": self.collector_config.demand_training_policy,
                "training_cohort_counts": (demand.diagnostics.training_cohort_counts),
                "training_cohort_shares": {
                    "verified": demand.diagnostics.verified_share,
                    "unverified": demand.diagnostics.unverified_share,
                },
                "contamination_risk": (
                    demand.diagnostics.unidentified_ev_contamination_risk
                ),
                "configuration": {
                    "horizon_hours": self.config.horizon_hours,
                    "history_days": self.collector_config.reserve_history_days,
                    "fallback_mode": self.collector_config.reserve_fallback_mode,
                },
                "input_summary": demand.diagnostics.model_dump(mode="json"),
                "confidence": demand.confidence,
                "confidence_score": demand.confidence_score,
            },
            points=points,
        )

    def _check_deadline(self, started: float) -> None:
        if self.monotonic() - started > self.config.max_runtime_seconds:
            raise TimeoutError("Forecast operation exceeded configured runtime")

    def _score_shadow_outcomes(
        self, repository: Any, *, now: datetime, started: float
    ) -> int:
        pending = repository.pending_shadow_decisions_for_scoring(
            now=now,
            delay_minutes=self.shadow_config.outcome_scoring_delay_minutes,
            scoring_version=OUTCOME_SCORING_VERSION,
        )
        stored = 0
        for decision in pending:
            self._check_deadline(started)
            detail = repository.shadow_decision_detail_read_only(int(decision["id"]))
            if detail is None:
                continue
            rows = repository.shadow_outcome_observations_read_only(
                start=decision["selected_start_utc"],
                end=decision["selected_end_utc"],
            )
            outcome = score_shadow_outcome(
                decision_run=decision,
                candidates=detail["candidates"],
                observations=rows,
                scored_at_utc=now,
            )
            if repository.save_shadow_outcome(outcome) is not None:
                stored += 1
        if pending:
            LOGGER.info(
                "Shadow outcome scoring matured=%s stored=%s", len(pending), stored
            )
        return stored


def _represented_calibration_rollup_dates(
    rows: list[dict[str, Any]], *, training_policy: str
) -> set[date]:
    """Return dates with all current-identity horizon rollups."""
    represented_horizons: dict[date, set[str]] = {}
    for row in rows:
        if (
            row.get("forecast_type") == "baseline_household_load"
            and row.get("model_version") == FORECAST_MODEL_VERSION
            and row.get("alignment_version") == FULL_FIVE_MINUTE_ALIGNMENT
            and row.get("training_policy") == training_policy
            and row.get("calculated_at_utc") is not None
        ):
            represented_horizons.setdefault(row["rollup_date"], set()).add(
                str(row.get("horizon_bucket"))
            )
    return {
        rollup_date
        for rollup_date, horizons in represented_horizons.items()
        if horizons == set(HORIZON_NAMES)
    }


def _decision_calibration_gate(
    repository: Any,
    *,
    forecast_snapshot: dict[str, Any] | None,
    rollup_status: dict[str, Any] | None,
    collector_config: CollectorConfig,
    timezone_name: str,
    now: datetime,
) -> CalibrationGate:
    """Bind the gate to the exact linked run and completed local-date evidence."""
    zone = ZoneInfo(timezone_name)
    local_today = now.astimezone(zone).date()
    start_date = local_today - timedelta(days=collector_config.calibration_window_days)
    rows, truncated = repository.forecast_rollup_rows_read_only(
        after_date=start_date,
        before_date=local_today,
    )
    identity = CalibrationIdentity(
        forecast_type="baseline_household_load",
        model_version=FORECAST_MODEL_VERSION,
        alignment_version=FULL_FIVE_MINUTE_ALIGNMENT,
        training_policy=collector_config.demand_training_policy,
    )
    report = calculate_forecast_calibration_from_rollups(
        rows,
        current_identity=identity,
        minimum_complete_dates=collector_config.calibration_min_complete_days,
        complete_day_coverage_percent=(
            collector_config.calibration_complete_day_coverage_percent
        ),
        minimum_weekday_dates=collector_config.calibration_min_weekday_days,
        minimum_weekend_dates=collector_config.calibration_min_weekend_days,
        requested_start=datetime.combine(
            start_date, datetime.min.time(), zone
        ).astimezone(UTC),
        requested_end=datetime.combine(
            local_today, datetime.min.time(), zone
        ).astimezone(UTC),
        truncated=truncated,
    )
    metadata = (forecast_snapshot or {}).get("metadata_json") or {}
    matches = bool(
        forecast_snapshot
        and forecast_snapshot.get("forecast_type") == identity.forecast_type
        and forecast_snapshot.get("model_version") == identity.model_version
        and metadata.get("alignment_version") == identity.alignment_version
        and metadata.get("training_policy") == identity.training_policy
    )
    backfill_complete = bool(
        rollup_status and rollup_status.get("current_identity_complete")
    )
    blocks = list(report.quality_blocks)
    if not backfill_complete and "rollup_backfill_incomplete" not in blocks:
        blocks.append("rollup_backfill_incomplete")
    return CalibrationGate(
        identity=identity.model_dump(),
        identity_matches=matches,
        status=report.status,
        independent_evidence_sufficient=report.independent_evidence_sufficient,
        required_horizons_present=report.required_horizons_present,
        quality_blocks=tuple(blocks),
        rollup_backfill_complete=backfill_complete,
    )


def _safe_failure(exc: Exception) -> str:
    """Return a bounded class-only failure summary with no option/secret values."""
    from energy_optimizer.db.forecast_scoring import ScoringSelectionBudgetExceeded

    if isinstance(exc, ScoringSelectionBudgetExceeded):
        return "Forecast scoring selection budget exceeded"
    if isinstance(exc, TimeoutError):
        return "Configured forecast runtime exceeded"
    return f"{type(exc).__name__} during forecast operation"[:500]


def build_reserve_forecast_reconciliation(
    estimate: Any, forecast_run: ForecastRun
) -> dict[str, Any]:
    """Explain how reserve demand spans the linked forecast's aligned start."""
    evaluation = estimate.evaluation_time_local.astimezone(UTC)
    reserve_end = estimate.forecast_end_local.astimezone(UTC)
    linked_start = forecast_run.horizon_start_utc.astimezone(UTC)
    linked_end = forecast_run.horizon_end_utc.astimezone(UTC)
    linked_intervals = {
        (
            point.period_start_utc.astimezone(UTC),
            point.period_end_utc.astimezone(UTC),
        ): point
        for point in forecast_run.points
    }
    gap_end = min(linked_start, reserve_end)
    gap_energy = 0.0
    shared_reserve_energy = 0.0
    shared_linked_energy = 0.0
    shared_count = 0
    for slot in estimate.demand_forecast.slot_decisions:
        start = slot.period_start_local.astimezone(UTC)
        end = slot.period_end_local.astimezone(UTC)
        if end <= gap_end:
            gap_energy += slot.expected_energy_kwh
        linked_point = linked_intervals.get((start, end))
        if linked_point is not None:
            shared_count += 1
            shared_reserve_energy += slot.expected_energy_kwh
            shared_linked_energy += float(linked_point.expected_value) / 12_000
    total = float(estimate.demand_forecast.expected_energy_kwh)
    boundary_remainder = max(total - gap_energy - shared_reserve_energy, 0.0)
    reconciled = gap_energy + shared_reserve_energy + boundary_remainder
    return {
        "semantics": "reserve_starts_at_evaluation_with_partial_boundaries",
        "evaluation_time_utc": evaluation.isoformat(),
        "reserve_horizon_start_utc": (
            estimate.forecast_start_local.astimezone(UTC).isoformat()
        ),
        "reserve_horizon_end_utc": reserve_end.isoformat(),
        "linked_forecast_start_utc": linked_start.isoformat(),
        "linked_forecast_end_utc": linked_end.isoformat(),
        "history_as_of_utc": evaluation.isoformat(),
        "alignment_gap_minutes": round(
            max((gap_end - evaluation).total_seconds() / 60, 0.0), 6
        ),
        "alignment_gap_demand_kwh": round(gap_energy, 6),
        "shared_full_interval_count": shared_count,
        "shared_full_interval_reserve_demand_kwh": round(shared_reserve_energy, 6),
        "shared_full_interval_linked_demand_kwh": round(shared_linked_energy, 6),
        "reserve_only_boundary_demand_kwh": round(boundary_remainder, 6),
        "reserve_expected_household_demand_kwh": round(total, 6),
        "reconciled_reserve_demand_kwh": round(reconciled, 6),
        "reconciliation_error_kwh": round(total - reconciled, 9),
        "linked_operational_point_count": len(forecast_run.points),
        "linked_operational_points_are_full_five_minutes": all(
            point.period_end_utc - point.period_start_utc == timedelta(minutes=5)
            for point in forecast_run.points
        ),
        "linked_forecast_demand_is_not_added_to_reserve_total": True,
    }
