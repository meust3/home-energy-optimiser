"""Prepare an isolated solar-use scenario from an immutable battery decision."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, time, timedelta
from math import isclose, isfinite
from typing import Any
from zoneinfo import ZoneInfo

from energy_optimizer.shadow_decisioning import ShadowDecisionResult
from energy_optimizer.solar_export_replay import SolarInputs, prepare_solar_inputs
from energy_optimizer.solar_headroom import (
    DEFAULT_REFILL_P50_WEIGHT,
    SAMPLE,
    VERSION,
    HeadroomConfig,
    Vehicle,
    plan_solar_headroom,
    review_times,
)
from energy_optimizer.timestamps import aware_datetime, json_safe, native_json


@dataclass(frozen=True, kw_only=True)
class VehicleChargeTarget:
    """Optional, explicit vehicle battery target for a read-only comparison."""

    target_percent: float
    usable_kwh: float
    weekday_departure: time | None = None
    weekend_departure: time | None = None

    def __post_init__(self) -> None:
        if (
            not _positive_or_zero(self.target_percent)
            or not 0 < self.target_percent <= 100
        ):
            raise ValueError("Vehicle target must be above 0 and at most 100%")
        if not _positive_or_zero(self.usable_kwh) or self.usable_kwh <= 0:
            raise ValueError("Vehicle usable capacity must be positive")
        for cutoff in (self.weekday_departure, self.weekend_departure):
            if cutoff is not None and (
                type(cutoff) is not time or cutoff.tzinfo is not None or cutoff.fold
            ):
                raise ValueError("Departure must be a local time")

    @classmethod
    def from_settings(
        cls,
        *,
        target_percent: float = 0,
        usable_kwh: float = 0,
        weekday_departure: str = "",
        weekend_departure: str = "",
    ) -> VehicleChargeTarget | None:
        """All defaults disable the target. A partial setup is invalid."""
        if not _positive_or_zero(target_percent) or not _positive_or_zero(usable_kwh):
            raise ValueError("Invalid vehicle target or capacity")

        def cutoff(value: str) -> time | None:
            if value == "":
                return None
            if type(value) is not str or len(value) != 5 or value[2] != ":":
                raise ValueError("Expected local departure in HH:MM")
            return time.fromisoformat(value)

        weekday, weekend = cutoff(weekday_departure), cutoff(weekend_departure)
        if target_percent == usable_kwh == 0 and weekday is weekend is None:
            return None
        return cls(
            target_percent=target_percent,
            usable_kwh=usable_kwh,
            weekday_departure=weekday,
            weekend_departure=weekend,
        )

    def scheduled_departure(
        self, created: datetime, timezone_name: str
    ) -> tuple[datetime | None, str]:
        local = created.astimezone(ZoneInfo(timezone_name))
        weekday = local.weekday() < 5
        cutoff = self.weekday_departure if weekday else self.weekend_departure
        if cutoff is None:
            return None, "direct_solar_only"
        ready = datetime.combine(local.date(), cutoff, local.tzinfo)
        if ready.utcoffset() != ready.replace(fold=1).utcoffset():
            raise ValueError("Ambiguous or missing local departure")
        return ready, "weekday" if weekday else "weekend"


def headroom_snapshot(
    decision: ShadowDecisionResult,
    *,
    observation: dict | None,
    forecast: dict | None,
    reserve: dict | None,
) -> dict:
    """Retain the original linked inputs separately from any later readings."""
    return {
        "decision": {
            "created_at_utc": decision.created_at_utc,
            "forecast_run_id": decision.input_snapshot.get("forecast_run_id"),
            "reserve_run_id": decision.input_snapshot.get("reserve_run_id"),
            "input_hash": decision.input_hash,
            "input_snapshot_json": decision.input_snapshot,
            "constraint_snapshot_json": decision.constraint_snapshot,
            "assumption_snapshot_json": decision.assumption_snapshot,
        },
        "forecast": forecast,
        "observation": observation,
        "reserve": reserve,
    }


def with_solar_headroom(
    decision: ShadowDecisionResult,
    *,
    observation: dict | None,
    forecast: dict | None,
    reserve: dict | None,
    charger_kw: float,
    timezone_name: str,
    recent_observations: list[dict] | None = None,
    charger_reading: dict | None = None,
    ev_only: bool = False,
    vehicle_target: VehicleChargeTarget | None = None,
) -> ShadowDecisionResult:
    """Supplement only the explanation. Leave ranking, hash and selection intact."""
    snapshot = headroom_snapshot(
        decision, observation=observation, forecast=forecast, reserve=reserve
    )
    snapshot["recent_observations"] = recent_observations
    if charger_reading is not None:
        snapshot["charger_reading"] = charger_reading
    scenario = replay_headroom(
        snapshot,
        charger_kw=charger_kw,
        timezone_name=timezone_name,
        ev_only=ev_only,
        vehicle_target=vehicle_target,
    )
    if "outside_morning_planning_window" in scenario["blockers"]:
        return decision
    return replace(
        decision, explanation={**decision.explanation, "solar_headroom": scenario}
    )


def headroom_report(
    snapshots: list[dict],
    *,
    charger_kw: float = 0,
    refill_p50_weight: float | None = None,
    ev_only: bool = False,
    vehicle_target: VehicleChargeTarget | None = None,
) -> dict[str, Any]:
    """Count independent decision snapshots. Never sum overlapping proposals."""
    if not isinstance(snapshots, list) or not 1 <= len(snapshots) <= 200:
        raise ValueError("Provide 1-200 local decision snapshots")
    results = [
        replay_headroom(
            s,
            charger_kw=charger_kw,
            refill_p50_weight=refill_p50_weight,
            ev_only=ev_only,
            vehicle_target=vehicle_target,
        )
        for s in snapshots
    ]
    return dict(
        policy_version=VERSION,
        ev_only=ev_only,
        no_command_issued=True,
        database_write_performed=False,
        snapshot_count=len(results),
        results=results,
        action_counts=dict(Counter(r["action"] for r in results)),
        blocker_counts=dict(Counter(b for r in results for b in r["blockers"])),
    )


def _blocked(*reasons: str) -> dict[str, Any]:
    return dict(
        policy_version=VERSION,
        action="HOLD",
        blockers=sorted(set(reasons)),
        no_command_issued=True,
        execution_ready=False,
        database_write_performed=False,
        next_ev_ac_kwh=0.0,
        next_export_kwh=0.0,
        windows=[],
        reasons=[],
    )


def _validate_links(snapshot: dict, inputs: SolarInputs) -> list[str]:
    obs, reserve = snapshot["observation"], snapshot["reserve"]
    decision = snapshot["decision"]
    evidence = native_json(decision["input_snapshot_json"])
    constraints = native_json(decision["constraint_snapshot_json"])
    observed = aware_datetime(obs["observed_at_utc"])
    issues = []
    forecast = snapshot["forecast"]
    if (
        aware_datetime(forecast["created_at_utc"]) != inputs.created
        or aware_datetime(reserve["evaluation_timestamp_utc"]) != inputs.created
        or forecast.get("forecast_type") != "baseline_household_load"
        or native_json(forecast.get("metadata_json")).get("alignment_version")
        != "full_5m_v1"
    ):
        issues.append("forecast_or_reserve_boundary_mismatch")
    if any(
        type(value) not in (float, int)
        or not isfinite(value)
        or not 0 <= value <= inputs.config.capacity_kwh
        for value in (
            inputs.floor,
            reserve.get("technical_reserve_kwh"),
            reserve.get("emergency_reserve_kwh"),
        )
    ):
        issues.append("reserve_components_unverified")
    elif (
        reserve.get("capacity_capped_reserve_kwh", inputs.floor) != inputs.floor
        or constraints.get("recommended_reserve_kwh", inputs.floor) != inputs.floor
        or reserve.get("technical_reserve_kwh", 0) > inputs.floor
        or reserve.get("emergency_reserve_kwh", 0) > inputs.floor
    ):
        issues.append("reserve_mismatch")
    if (
        not decision.get("forecast_run_id")
        or not decision.get("reserve_run_id")
        or reserve.get("forecast_run_id") != decision["forecast_run_id"]
        or aware_datetime(reserve["observation_timestamp_utc"]) != observed
        or aware_datetime(evidence["observation_collected_at_utc"]) != observed
    ):
        issues.append("snapshot_link_mismatch")
    if (
        constraints.get("common_blockers")
        or obs.get("sign_convention_status") != "confirmed"
        or obs.get("telemetry_is_healthy") is False
    ):
        issues.append("battery_state_unverified")
    soc = obs.get("battery_soc_percent")
    if (
        type(soc) not in (int, float)
        or not 0 <= soc <= 100
        or inputs.energy is None
        or not isclose(
            inputs.config.capacity_kwh * soc / 100, inputs.energy, abs_tol=0.001
        )
    ):
        issues.append("soc_energy_mismatch")
    demand = reserve.get("ev_demand_kwh")
    need = obs.get("ev_energy_required_kwh")
    if (
        demand is None
        or demand < 0
        or (need is not None and need < 0)
        or not isclose(demand, need if need is not None else 0, abs_tol=0.001)
    ):
        issues.append("ev_reserve_mismatch")
    return issues


def _positive_or_zero(value: Any) -> bool:
    return type(value) in (float, int) and isfinite(value) and value >= 0


def _station_power(sample: dict, obs: dict, created: datetime) -> float | None:
    """Allow only a contemporaneous raw AC reading from this collection."""
    if not isinstance(sample, dict):
        return None
    try:
        reported = aware_datetime(sample["last_reported"]).astimezone(UTC)
        slot = aware_datetime(sample["slot_utc"])
    except (ValueError, TypeError, KeyError, OverflowError):
        return None
    if (
        slot != aware_datetime(obs["slot_utc"])
        or not timedelta(0) <= created - reported <= timedelta(minutes=2)
        or sample.get("unit") not in ("W", "kW")
        or not _positive_or_zero(sample.get("power"))
    ):
        return None
    watts = sample["power"] * (1000.0 if sample["unit"] == "kW" else 1.0)
    prior = obs.get("ev_power_w")
    if not isfinite(watts) or (prior is not None and prior != watts):
        return None
    return watts


def _observation_issues(obs: dict, created: datetime) -> list[str]:
    issues = []
    observed = aware_datetime(obs["observed_at_utc"])
    current = review_times(created)["next_review_utc"] - SAMPLE
    if (
        aware_datetime(obs["slot_utc"]) != current
        or not current <= observed <= created
        or obs.get("reprocessed_at_utc") is not None
        or obs.get("telemetry_is_healthy") is not True
        or obs.get("sign_convention_status") != "confirmed"
        or not _positive_or_zero(obs.get("pv_power_w"))
        or not _positive_or_zero(obs.get("house_consumption_w"))
        or not _positive_or_zero(obs.get("battery_soc_percent"))
        or obs["battery_soc_percent"] > 100
    ):
        issues.append("current_observation_unverified")
    updated = obs.get("ev_telemetry_updated_at_utc")
    if (
        not updated
        or aware_datetime(updated) > observed
        or created - aware_datetime(updated) > timedelta(minutes=15)
    ):
        issues.append("vehicle_timestamp_unverified")
    return issues


def _current_issues(
    obs: dict, created: datetime, charger_kw: float, *, has_target: bool
) -> list[str]:
    issues = _observation_issues(obs, created)
    current = review_times(created)["next_review_utc"] - SAMPLE
    power = obs.get("ev_power_w")
    if obs.get("ev_charging_active") is True:
        if not (
            not issues
            and obs.get("ev_plugged_in") is True
            and obs.get("ev_at_home") is True
            and _positive_or_zero(power)
            and 0 < power <= min(charger_kw * 1000, obs["house_consumption_w"])
            and (
                _positive_or_zero(obs.get("ev_energy_required_kwh"))
                or (has_target and obs.get("ev_energy_required_kwh") is None)
            )
            and created > current
        ):
            issues.append("charger_not_idle")
    elif power not in (0, None):
        issues.append("charger_not_idle")
    return issues


def _inputs(
    snapshot: dict,
    obs: dict,
    timezone_name: str,
    review_at: datetime | None = None,
    *,
    ev_only: bool = False,
) -> SolarInputs:
    observation, offsets = _amber_intervals(obs)
    inputs = prepare_solar_inputs(
        {**snapshot, "observation": observation},
        timezone_name=timezone_name,
        export_before=time(9),
        recharge_deadline=time(16),
        headroom=True,
        headroom_review_utc=review_at,
        ev_only=ev_only,
    )
    inputs.provenance["amber_start_offsets_interpreted"] = offsets
    return inputs


def _amber_intervals(observation: dict) -> tuple[dict, int]:
    """Apply only the documented Amber +1s boundary convention to a local copy."""
    copied = dict(observation)
    count = 0
    for key in ("amber_import_forecast_json", "amber_export_forecast_json"):
        rows = native_json(observation.get(key)) or []
        if len(rows) > 600:
            raise ValueError("Price payload exceeds bound")
        copied[key] = []
        for row in rows:
            duration = row.get("duration")
            start = aware_datetime(row["start_time"]).astimezone(UTC)
            end = aware_datetime(row["end_time"]).astimezone(UTC)
            if (
                duration in (5, 30)
                and end.minute % duration == end.second == end.microsecond == 0
            ):
                boundary = end - timedelta(minutes=duration)
                if start == boundary + timedelta(seconds=1):
                    row = {**row, "start_time": boundary}
                    count += 1
            copied[key].append(row)
    return copied, count


def _open_charge_kwh(created: datetime, ongoing_kw: float) -> float:
    start = review_times(created)["next_interval_start_utc"]
    return ongoing_kw * (start - created).total_seconds() / 3600


def _target_observation(
    obs: dict,
    target: VehicleChargeTarget,
    details: dict,
    reasons: list[str],
    issues: list[str],
    *,
    created: datetime,
    timezone_name: str,
    charger_kw: float,
) -> dict:
    """Cap a local copy only after validating the unmodified linked request."""
    soc = obs.get("ev_vehicle_soc_percent")
    if not (
        obs.get("ev_telemetry_fresh") is True
        and obs.get("ev_vehicle_online") is True
        and _positive_or_zero(soc)
        and soc <= 100
    ):
        issues.append("vehicle_soc_unverified")
        return obs
    if obs.get("ev_at_home") is not True:
        issues.append("home_unverified")
        return obs
    requested = obs.get("ev_energy_required_kwh")
    if requested is not None and not _positive_or_zero(requested):
        issues.append("ev_need_unverified")
        return obs
    gap = max(0.0, target.target_percent - soc) / 100 * target.usable_kwh
    reasons.append("vehicle_soc_target")
    # Cover stale-but-accepted SOC up to the decision, then reserve the
    # unfinished block exactly once in _plan, for both request sources.
    ongoing_kw = charger_kw if obs.get("ev_charging_active") is True else 0
    age = created - aware_datetime(obs["ev_telemetry_updated_at_utc"])
    lag = ongoing_kw * age.total_seconds() / 3600
    if lag:
        reasons.append("vehicle_telemetry_lag_allowance")
    ongoing = _open_charge_kwh(created, ongoing_kw)
    budget = max(0.0, gap - lag)
    if requested is not None and requested < budget:
        reasons.append("ev_request_limits_target")
        budget = requested
    ready, basis = target.scheduled_departure(created, timezone_name)
    explicit = obs.get("ev_ready_by_local")
    if explicit is not None:
        departure = aware_datetime(explicit)
        if ready is None or departure <= ready:
            ready, basis = departure, "explicit"
    if basis in {"weekday", "weekend"}:
        reasons.append("scheduled_departure")
    details.update(
        ev_departure_basis=basis,
        ev_target_percent=target.target_percent,
        ev_usable_kwh=target.usable_kwh,
        ev_soc_percent=soc,
        ev_target_gap_kwh=gap,
        ev_telemetry_allowance_kwh=lag,
        ev_target_budget_ac_kwh=max(0.0, budget - ongoing),
    )
    if gap == 0:
        issues.append("vehicle_target_reached")
    elif budget <= ongoing:
        issues.append("vehicle_target_budget_exhausted")
    return {**obs, "ev_energy_required_kwh": budget, "ev_ready_by_local": ready}


def _confirmed_interval(
    inputs: SolarInputs,
    obs: dict,
    proof: dict,
    now: datetime,
    target: VehicleChargeTarget,
    charger_kw: float,
) -> tuple[SolarInputs, dict]:
    """Reprice only the unelapsed part of the slot of an owned EV session.

    The guard must confirm ownership and validate station and site readings
    before supplying this evidence. The linked collector may have sampled
    just before charging began. Its vehicle and site health still apply.
    """
    end = review_times(inputs.created)["next_review_utc"]
    reported = aware_datetime(proof["reported_at_utc"]).astimezone(UTC)
    updated = aware_datetime(proof["ev_telemetry_updated_at_utc"]).astimezone(UTC)
    prior_soc = obs.get("ev_vehicle_soc_percent")
    power = proof["ev_power_w"]
    if not (
        inputs.created < now < end
        and end - SAMPLE < reported <= now
        and now - reported <= timedelta(minutes=2)
        and aware_datetime(obs["ev_telemetry_updated_at_utc"]) <= updated <= now
        and now - updated <= timedelta(minutes=15)
        and all(
            obs.get(key) is True
            for key in (
                "ev_plugged_in",
                "ev_vehicle_online",
                "ev_telemetry_fresh",
                "ev_at_home",
            )
        )
        and type(obs.get("ev_charging_active")) is bool
        and _positive_or_zero(prior_soc)
        and prior_soc < target.target_percent
        and _positive_or_zero(charger_kw)
        and 0 < charger_kw <= 7
        and _positive_or_zero(proof["house_consumption_w"])
        and _positive_or_zero(proof["pv_power_w"])
        and _positive_or_zero(proof["battery_soc_percent"])
        and proof["battery_soc_percent"] <= 100
        and _positive_or_zero(power)
        and 0 < power <= min(charger_kw * 1000, proof["house_consumption_w"])
    ):
        raise ValueError("Unverified EV continuation evidence")
    # Slice the validated load and solar intervals together. Rebuilding at
    # now would lose the parent's original partial reserve interval.
    first = next(
        (i for i, s in enumerate(inputs.slots) if s.start_utc <= now < s.end_utc), None
    )
    if first is None:
        raise ValueError("Missing EV continuation interval")
    slots = inputs.slots[first:]
    slots[0] = replace(slots[0], start_utc=now)
    energy = inputs.config.capacity_kwh * proof["battery_soc_percent"] / 100
    current = dict(
        obs,
        battery_soc_percent=proof["battery_soc_percent"],
        battery_energy_estimate_kwh=energy,
        pv_power_w=proof["pv_power_w"],
        house_consumption_w=proof["house_consumption_w"],
        ev_power_w=power,
        ev_charging_active=True,
        ev_vehicle_soc_percent=proof["ev_soc_percent"],
        ev_telemetry_updated_at_utc=updated,
        observed_at_utc=now,
    )
    inputs.provenance.update(
        confirmed_ev_only=True,
        original_review_utc=inputs.created,
        charger_power_w=power,
        charger_reported_at_utc=reported,
    )
    return (
        replace(
            inputs, created=now, energy=energy, slots=slots, p50=inputs.p50[first:]
        ),
        current,
    )


def replay_headroom(
    snapshot: dict[str, Any],
    *,
    refill_p50_weight: float | None = None,
    charger_kw: float = 0,
    timezone_name: str = "Australia/Brisbane",
    ev_only: bool = False,
    vehicle_target: VehicleChargeTarget | None = None,
    confirmed_ev: dict | None = None,
    confirmed_at: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate only forecasts known at creation. Invalid snapshots fail closed."""
    times = {}
    try:
        issued = aware_datetime(snapshot["decision"]["created_at_utc"]).astimezone(UTC)
        review = snapshot.get("review")
        source = snapshot if review is None else review
        created = (
            issued
            if review is None
            else aware_datetime(review["created_at_utc"]).astimezone(UTC)
        )
        times = json_safe(review_times(created))
        continuing = confirmed_ev is not None or confirmed_at is not None
        if continuing:
            if not (
                isinstance(confirmed_ev, dict)
                and confirmed_at is not None
                and ev_only is True
                and vehicle_target is not None
            ):
                return {**times, **_blocked("ev_continuation_unverified")}
            confirmed_at = aware_datetime(confirmed_at).astimezone(UTC)
            times = json_safe(review_times(confirmed_at))
            if not created < confirmed_at < review_times(created)["next_review_utc"]:
                return {**times, **_blocked("ev_continuation_outside_slot")}
        # Only the Brisbane EV-only target uses the earlier review window.
        # Mixed scenarios retain their original timing even when plugged in.
        early_ev = (
            ev_only is True
            and timezone_name == "Australia/Brisbane"
            and vehicle_target is not None
            and vehicle_target.target_percent == 100
            and vehicle_target.weekday_departure
            == vehicle_target.weekend_departure
            == time(7)
        )
        opening_hour = 4 if early_ev else 5
        zone = ZoneInfo(timezone_name)
        if any(
            not opening_hour <= dt.astimezone(zone).hour < 9 for dt in (issued, created)
        ):
            return {**times, **_blocked("outside_morning_planning_window")}
        if review is not None:
            first = review_times(issued)["next_review_utc"]
            if not first <= created < first + 5 * SAMPLE:
                return {**times, **_blocked("forecast_review_expired_or_early")}
        if len(snapshot["forecast"]["points"]) > 600:
            return {**times, **_blocked("forecast_payload_exceeds_bound")}
        inputs = _inputs(
            snapshot, snapshot["observation"], timezone_name, ev_only=ev_only
        )
        issues = list(inputs.blockers)
        if not set(issues) - {"power_limits_unknown"}:
            issues.extend(_validate_links(snapshot, inputs))
        obs = source["observation"]
        if not continuing and (
            "charger_reading" in snapshot or "charger_reading" in source
        ):
            # Never carry an earlier station sample into a later review.
            watts = _station_power(source.get("charger_reading", {}), obs, created)
            if watts is None:
                issues.append("station_reading_unverified")
            else:
                obs = {**obs, "ev_power_w": watts}
        if continuing:
            issues.extend(_observation_issues(obs, created))
        else:
            issues.extend(
                _current_issues(
                    obs, created, charger_kw, has_target=vehicle_target is not None
                )
            )
        if review is not None and not issues:
            inputs = _inputs(snapshot, obs, timezone_name, created, ev_only=ev_only)
            issues.extend(inputs.blockers)
            energy = inputs.config.capacity_kwh * obs["battery_soc_percent"] / 100
            measured = obs.get("battery_energy_estimate_kwh")
            if measured is not None and (
                not _positive_or_zero(measured)
                or not isclose(measured, energy, abs_tol=0.001)
            ):
                issues.append("soc_energy_mismatch")
            inputs = replace(inputs, energy=energy)
        inputs.provenance["forecast_created_at_utc"] = issued
        inputs.provenance["interim_review"] = review is not None
        if continuing and not issues:
            if any(
                aware_datetime(row["observed_at_utc"]) > created
                for row in source.get("recent_observations") or []
            ):
                return {**times, **_blocked("future_input_rejected")}
            inputs, obs = _confirmed_interval(
                inputs, obs, confirmed_ev, confirmed_at, vehicle_target, charger_kw
            )
            created = inputs.created
            issues.extend(_current_issues(obs, created, charger_kw, has_target=True))
        elif "charger_reading" in source and not issues:
            inputs.provenance["charger_power_w"] = obs["ev_power_w"]
            inputs.provenance["charger_reported_at_utc"] = source["charger_reading"][
                "last_reported"
            ]
        target_details: dict = {}
        target_reasons: list[str] = []
        if (
            vehicle_target is not None
            and obs.get("ev_plugged_in") is True
            and not issues
        ):
            obs = _target_observation(
                obs,
                vehicle_target,
                target_details,
                target_reasons,
                issues,
                created=created,
                timezone_name=timezone_name,
                charger_kw=charger_kw,
            )
        if issues:
            result = {**times, **_blocked(*issues)}
        else:
            reserve = snapshot["reserve"]
            if refill_p50_weight is None:
                # This affects only the secondary refill test after 09:00.
                # Keep the low-solar morning cover and all explicit replay weights.
                refill_p50_weight = (
                    1.0
                    if early_ev
                    and obs.get("ev_plugged_in") is True
                    and 5 <= created.astimezone(zone).hour < 7
                    else DEFAULT_REFILL_P50_WEIGHT
                )
            floor = max(
                reserve["technical_reserve_kwh"], reserve["emergency_reserve_kwh"]
            )
            result = _plan(
                obs,
                inputs,
                charger_kw,
                floor,
                refill_p50_weight=refill_p50_weight,
                ev_only=ev_only,
                recent_observations=source.get("recent_observations"),
                timezone_name=timezone_name,
            )
            result["technical_reserve_kwh"] = reserve["technical_reserve_kwh"]
            result["emergency_reserve_kwh"] = reserve["emergency_reserve_kwh"]
        result.update(target_details)
        if continuing:
            result["confirmed_ev_only"] = True
        result["reasons"].extend(target_reasons)
        result["linked_reserve_kwh"] = inputs.floor
        result.update(
            provenance=json_safe(inputs.provenance), database_write_performed=False
        )
        return result
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return {**times, **_blocked("invalid_snapshot_or_assumptions")}


def _near_term_inputs(obs: dict, inputs: SolarInputs, ongoing_kw: float) -> SolarInputs:
    """Carry adverse measured conditions through the next eligible interval."""
    start = review_times(inputs.created)["next_interval_start_utc"]
    stop = start + SAMPLE
    # Only a validated, direct AC measurement can be removed from site load.
    site_kw = (
        obs["house_consumption_w"] - (obs["ev_power_w"] if ongoing_kw else 0)
    ) / 1000
    pv_kw = obs["pv_power_w"] / 1000
    slots = [
        (
            replace(
                s,
                household_kw=max(s.household_kw, site_kw)
                + (ongoing_kw if s.start_utc < start else 0),
                solar_p10_kw=min(s.solar_p10_kw, pv_kw),
            )
            if s.start_utc < stop
            else s
        )
        for s in inputs.slots
    ]
    p50 = [
        min(value, pv_kw) if s.start_utc < stop else value
        for s, value in zip(slots, inputs.p50, strict=True)
    ]
    return replace(inputs, slots=slots, p50=p50)


def _plan(
    obs: dict,
    inputs: SolarInputs,
    charger_kw: float,
    floor: float,
    *,
    refill_p50_weight: float = DEFAULT_REFILL_P50_WEIGHT,
    recent_observations: list[dict] | None = None,
    timezone_name: str = "Australia/Brisbane",
    ev_only: bool = False,
) -> dict[str, Any]:
    config = HeadroomConfig(
        **asdict(inputs.config),
        charger_kw=charger_kw,
        refill_p50_weight=refill_p50_weight,
        ev_only=ev_only,
    )
    # Finish the in-progress interval at the configured ceiling on both paths.
    # Only the remaining need can be allocated from the next boundary onward.
    ongoing_kw = charger_kw if obs.get("ev_charging_active") is True else 0
    inputs = _near_term_inputs(obs, inputs, ongoing_kw)
    ongoing = _open_charge_kwh(inputs.created, ongoing_kw)
    need = obs.get("ev_energy_required_kwh")
    if ongoing:
        need = max(0, need - ongoing)
    ready = obs.get("ev_ready_by_local")
    vehicle = Vehicle(
        plugged_in=obs.get("ev_plugged_in"),
        fresh=obs.get("ev_telemetry_fresh") is True
        and obs.get("ev_vehicle_online") is True,
        at_home=obs.get("ev_at_home"),
        charging=False if ongoing else obs.get("ev_charging_active"),
        required_ac_kwh=need,
        ready_by_utc=(
            aware_datetime(ready).astimezone(UTC) if ready is not None else None
        ),
    )
    result = plan_solar_headroom(
        created_at_utc=inputs.created,
        initial_energy_kwh=inputs.energy,
        reserve_kwh=floor,
        slots=inputs.slots,
        solar_p50_kw=inputs.p50,
        morning_end_utc=inputs.before,
        recharge_deadline_utc=inputs.deadline,
        vehicle=vehicle,
        calibrated=inputs.calibrated,
        config=config,
        daily_solar_kwh=native_json(obs["solcast_today_kwh_json"]).get("estimate_kwh"),
        recent_observations=recent_observations,
        current_observation=obs,
        timezone_name=timezone_name,
    )
    if ongoing:
        result["ongoing_ac_kwh"] = ongoing
        result["reasons"].append("direct_charging_confirmed")
    return result
