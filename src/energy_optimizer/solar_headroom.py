"""Paired solar headroom scenarios. No execution or device dependencies."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from energy_optimizer.solar_export import (
    ExportConfig,
    ForecastSlot,
    incremental_value,
    incremental_wear_aud,
    simulate_battery,
)
from energy_optimizer.timestamps import aware_datetime, json_safe

VERSION = "solar-headroom-v8"
DEFAULT_REFILL_P50_WEIGHT = 0.9
EPS = 1e-8
SAMPLE = timedelta(minutes=5)
SURPLUS_SAMPLES = 6


@dataclass(frozen=True)
class HeadroomConfig(ExportConfig):
    strong_solar_kwh: float = 80.0
    high_solar_floor_percent: float = 10.0
    measured_surplus_floor_percent: float = 5.0
    charger_kw: float = 0
    minimum_session_minutes: int = 5
    surplus_minutes: int = 30
    refill_p50_weight: float = DEFAULT_REFILL_P50_WEIGHT
    refill_buffer_minutes: int = 30
    ev_only: bool = False

    def __post_init__(self) -> None:
        if type(self.ev_only) is not bool:
            raise ValueError("EV-only mode must be boolean")
        super().__post_init__()
        if (
            not _valid_number(self.refill_p50_weight)
            or not 0 <= self.refill_p50_weight <= 1
        ):
            raise ValueError("Refill P50 weight must be between 0 and 1")
        if (
            type(self.refill_buffer_minutes) is not int
            or not 0 <= self.refill_buffer_minutes <= 60
        ):
            raise ValueError("Refill buffer must be between 0 and 60 minutes")
        if self.strong_solar_kwh <= 0 or not (
            0
            < self.measured_surplus_floor_percent
            <= self.high_solar_floor_percent
            < 100
        ):
            raise ValueError("Invalid high-solar reserve assumptions")
        if (
            not 5 <= self.minimum_session_minutes <= 60
            or self.minimum_session_minutes % 5
        ):
            raise ValueError("Use a five-minute multiple from 5 to 60")
        if not 5 <= self.surplus_minutes <= 120 or self.surplus_minutes % 5:
            raise ValueError(
                "Surplus duration must be a five-minute multiple from 5 to 120"
            )


@dataclass(frozen=True)
class Vehicle:
    plugged_in: bool | None
    fresh: bool
    at_home: bool | None
    charging: bool | None
    required_ac_kwh: float | None = None
    ready_by_utc: datetime | None = None


def _hours(slot: ForecastSlot) -> float:
    return (slot.end_utc - slot.start_utc).total_seconds() / 3600


def _blocks(slots: list[ForecastSlot], minutes: int) -> list[range]:
    """Only complete, non-overlapping windows on the five-minute clock."""
    groups = []
    start = None
    for i, slot in enumerate(slots):
        if start is None:
            t = slot.start_utc
            if t.minute % 5 or t.second or t.microsecond:
                continue
            start = i
        duration = slot.end_utc - slots[start].start_utc
        if duration >= timedelta(minutes=minutes):
            groups.append(range(start, i + 1))
            start = None
    return groups


def _windows(slots: list[ForecastSlot], plan: dict[int, float]) -> list[dict]:
    windows = []
    for i in sorted(plan):
        slot = slots[i]
        if not windows or windows[-1]["end_utc"] != slot.start_utc:
            windows.append({"start_utc": slot.start_utc, "ac_kwh": 0.0})
        windows[-1]["end_utc"] = slot.end_utc
        windows[-1]["ac_kwh"] += plan[i]
    return windows


def _valid_number(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _vehicle_blocker(vehicle: Vehicle, config: HeadroomConfig) -> str | None:
    if vehicle.fresh is not True or type(vehicle.plugged_in) is not bool:
        return "plug_state_unverified"
    if vehicle.charging is not False:
        return "charging_or_idle_unknown"
    if vehicle.plugged_in:
        if vehicle.at_home is not True:
            return "home_unverified"
        if not _valid_number(vehicle.required_ac_kwh) or vehicle.required_ac_kwh <= 0:
            return "ev_need_unverified"
        if config.charger_kw <= 0:
            return "charger_limit_unknown"
    elif vehicle.required_ac_kwh is not None and (
        not _valid_number(vehicle.required_ac_kwh) or vehicle.required_ac_kwh != 0
    ):
        return "unallocated_ev_demand"
    return None


def _morning_requirement(
    slots: list[ForecastSlot], floor: float, config: HeadroomConfig
) -> tuple[datetime | None, float]:
    """Opening stored kWh to cover the house until sustained P10 surplus.

    A short burst of sunlight can reduce the next deficit but cannot undo an
    earlier shortfall. Only the static floor carries into the slot simulation.
    """
    draw = peak = 0.0
    crossover = None
    for slot in slots:
        net = slot.solar_p10_kw - slot.household_kw
        if net > EPS:
            crossover = crossover or slot.start_utc
            if slot.end_utc - crossover >= timedelta(minutes=config.surplus_minutes):
                return crossover, floor + peak
            draw -= (
                min(config.maximum_charge_kw, net)
                * config.charge_efficiency
                * _hours(slot)
            )
        else:
            crossover = None
            draw += max(0.0, -net) * _hours(slot) / config.discharge_efficiency
            peak = max(peak, draw)
    return None, floor + peak


def recent_power_window(created: datetime) -> tuple[datetime, datetime]:
    """Inclusive slot bounds for the preceding half hour, excluding the open slot."""
    created = created.astimezone(UTC)
    boundary = created.replace(minute=created.minute // 5 * 5, second=0, microsecond=0)
    return boundary - SURPLUS_SAMPLES * SAMPLE, boundary - SAMPLE


def review_times(created: datetime) -> dict[str, datetime]:
    """Never offer part of an interval already in progress."""
    created = aware_datetime(created).astimezone(UTC)
    _, previous = recent_power_window(created)
    current = previous + SAMPLE
    return {
        "created_at_utc": created,
        "next_review_utc": current + SAMPLE,
        "next_interval_start_utc": current if created == current else current + SAMPLE,
    }


def _measured_surplus(
    rows: list[dict] | None,
    current: dict | None,
    created: datetime,
    timezone_name: str,
) -> bool:
    if not isinstance(rows, list) or len(rows) != SURPLUS_SAMPLES or not current:
        return False
    first, _ = recent_power_window(created)
    local = created.astimezone(ZoneInfo(timezone_name))
    if first < local.replace(hour=5, minute=0, second=0, microsecond=0):
        return False
    # The open slot can veto a reversal but cannot count towards the half hour.
    for i, row in enumerate([*rows, current]):
        expected = first + i * SAMPLE
        try:
            slot = aware_datetime(row["slot_utc"])
            observed = aware_datetime(row["observed_at_utc"])
        except (ValueError, TypeError, KeyError, OverflowError):
            return False
        solar, site = row.get("pv_power_w"), row.get("house_consumption_w")
        if not (
            slot == expected
            and slot <= observed < expected + SAMPLE
            and observed <= created
            and row.get("telemetry_is_healthy") is True
            and row.get("reprocessed_at_utc") is None
            and _valid_number(solar)
            and _valid_number(site)
            and solar > site >= 0
        ):
            return False
    return True


def plan_solar_headroom(
    *,
    created_at_utc: datetime,
    initial_energy_kwh: float,
    reserve_kwh: float,
    slots: list[ForecastSlot],
    solar_p50_kw: list[float],
    morning_end_utc: datetime,
    recharge_deadline_utc: datetime,
    vehicle: Vehicle,
    config: HeadroomConfig,
    calibrated: bool,
    daily_solar_kwh: float | None = None,
    recent_observations: list[dict] | None = None,
    current_observation: dict | None = None,
    timezone_name: str = "Australia/Brisbane",
) -> dict[str, Any]:
    """Compare both paths with one advisory floor, independent of battery control."""
    created = aware_datetime(created_at_utc).astimezone(UTC)
    morning_end_utc = aware_datetime(morning_end_utc).astimezone(UTC)
    deadline = aware_datetime(recharge_deadline_utc).astimezone(UTC)
    result: dict[str, Any] = {
        "policy_version": VERSION,
        "action": "HOLD",
        "no_command_issued": True,
        "execution_ready": False,
        **review_times(created),
        "next_ev_ac_kwh": 0.0,
        "next_export_kwh": 0.0,
        "assumptions": asdict(config),
        "recharge_deadline_utc": deadline,
        "ev_ac_kwh": 0.0,
        "battery_export_kwh": 0.0,
        "windows": [],
        "blockers": [],
        "reasons": [],
    }
    blockers = result["blockers"]
    # EV-only has no sale path. Keep the actual calibration in provenance.
    if not config.ev_only and calibrated is not True:
        blockers.append("calibration_evidence_insufficient")
    if reason := _vehicle_blocker(vehicle, config):
        blockers.append(reason)
    if config.ev_only and vehicle.plugged_in is False:
        blockers.append("ev_only_export_disabled")
    export_known = config.maximum_export_kw > 0
    if min(config.maximum_charge_kw, config.maximum_discharge_kw) <= 0 or (
        not export_known and not config.ev_only
    ):
        blockers.append("power_limits_unknown")
    if config.ev_only and not export_known:
        result["reasons"].append("export_limit_unknown")
    if not all(
        _valid_number(x) and 0 <= x <= config.capacity_kwh
        for x in (reserve_kwh, initial_energy_kwh)
    ):
        blockers.append("battery_or_reserve_invalid")
    else:
        floor = max(reserve_kwh, config.capacity_kwh * config.minimum_soc_percent / 100)
        stage = "ordinary"
        if not _valid_number(daily_solar_kwh) or daily_solar_kwh < 0:
            stage = "daily_estimate_unavailable"
            daily_solar_kwh = None
        elif daily_solar_kwh >= config.strong_solar_kwh:
            stage = "high_solar"
            floor = config.capacity_kwh * config.high_solar_floor_percent / 100
            if _measured_surplus(
                recent_observations, current_observation, created, timezone_name
            ):
                stage = "measured_surplus"
                floor = (
                    config.capacity_kwh * config.measured_surplus_floor_percent / 100
                )
                first, last = recent_power_window(created)
                result.update(surplus_first_slot_utc=first, surplus_last_slot_utc=last)
        result.update(
            initial_energy_kwh=initial_energy_kwh,
            reserve_kwh=floor,
            reserve_stage=stage,
            reserve_percent=100 * floor / config.capacity_kwh,
            daily_solar_kwh=daily_solar_kwh,
        )
        if initial_energy_kwh <= floor:
            blockers.append("no_headroom_above_reserve")
    if (
        not created < morning_end_utc <= deadline <= created + timedelta(days=1)
        or not 1 <= len(slots) <= 600
        or slots[0].start_utc != created
        or slots[-1].end_utc != deadline
        or any(a.end_utc != b.start_utc for a, b in zip(slots, slots[1:], strict=False))
    ):
        blockers.append("forecast_coverage_invalid")
    if len(solar_p50_kw) != len(slots) or any(
        not _valid_number(p) or p < s.solar_p10_kw
        for p, s in zip(solar_p50_kw, slots, strict=True)
    ):
        blockers.append("solar_bands_invalid")
    if (
        "reserve_kwh" not in result
        or "forecast_coverage_invalid" in blockers
        or "solar_bands_invalid" in blockers
    ):
        return json_safe(result)
    takeover, needed = _morning_requirement(slots, floor, config)
    result.update(
        solar_takeover_utc=takeover,
        morning_required_kwh=needed,
        household_draw_kwh=needed - floor,
        morning_spare_kwh=max(0, initial_energy_kwh - needed) if takeover else None,
    )
    if takeover is None:
        blockers.append("sustained_solar_surplus_missing")
    if initial_energy_kwh < needed - EPS:
        blockers.append("insufficient_energy_until_solar")
    if blockers:
        return json_safe(result)
    typical = [
        replace(s, solar_p10_kw=kw) for s, kw in zip(slots, solar_p50_kw, strict=True)
    ]

    def simulate(curve: list[ForecastSlot], allocation: dict[int, float]) -> dict:
        if vehicle.plugged_in and allocation:
            curve = [
                (
                    replace(s, household_kw=s.household_kw + config.charger_kw)
                    if i in allocation
                    else s
                )
                for i, s in enumerate(curve)
            ]
        exports = {} if vehicle.plugged_in else allocation
        return simulate_battery(curve, exports, initial_energy_kwh, floor, config)

    baseline = simulate(slots, {})
    if any(
        p["grid_import_kwh"] > EPS and p["end_utc"] <= takeover
        for p in baseline["points"]
    ):
        blockers.append("household_needs_grid_before_solar")
        return json_safe(result)
    expected = simulate(typical, {})
    _describe_surplus(result, expected, typical, deadline, config)
    if blockers:
        return json_safe(result)
    blocks = _opportunities(slots, typical, config, vehicle, morning_end_utc, result)
    projected, model = baseline, expected
    plan: dict[int, float] = {}
    value = conservative_value = 0.0
    rejected: set[str] = set()

    # Preserve accepted P10 blocks. A confirmed departure or confirmed
    # disconnect may unlock a second refill check for the combined plan.
    blend_value = 0.0
    refill_slots = slots
    refill_baseline = baseline
    cutoff = deadline
    result["refill_basis"] = "p10"
    for adjusted in (False, True):
        if adjusted:
            if (
                blockers
                or "recharge_target_missed" not in rejected
                or not config.refill_p50_weight
                or (
                    vehicle.plugged_in
                    and (
                        vehicle.ready_by_utc is None
                        or aware_datetime(vehicle.ready_by_utc) > morning_end_utc
                        or sum(plan.values()) >= vehicle.required_ac_kwh - EPS
                    )
                )
            ):
                break
            adjust_from = (
                created.astimezone(ZoneInfo(timezone_name))
                .replace(hour=9, minute=0, second=0, microsecond=0)
                .astimezone(UTC)
            )
            cutoff = deadline - timedelta(minutes=config.refill_buffer_minutes)
            refill_slots = [
                (
                    replace(
                        s,
                        solar_p10_kw=s.solar_p10_kw
                        + config.refill_p50_weight * (p50 - s.solar_p10_kw),
                    )
                    if s.start_utc >= adjust_from
                    else s
                )
                for s, p50 in zip(slots, solar_p50_kw, strict=True)
            ]
            refill_baseline = simulate(refill_slots, {})
            if not vehicle.plugged_in:
                blend_value = incremental_value(
                    simulate(refill_slots, plan), refill_baseline, refill_slots, config
                )
            result.update(
                refill_adjustment_start_utc=adjust_from,
                adjusted_refill_cutoff_utc=cutoff,
                strict_rejected_windows=sorted(rejected),
            )
            rejected.clear()

        for block in blocks:
            if block.start in plan:
                continue
            if vehicle.plugged_in:
                if sum(plan.values()) >= vehicle.required_ac_kwh - EPS:
                    break
                trial = plan | {i: config.charger_kw * _hours(slots[i]) for i in block}
                if sum(trial.values()) > vehicle.required_ac_kwh + EPS:
                    rejected.add("remaining_need_below_session_energy")
                    break
            else:
                i = block.start
                s = slots[i]
                available = config.maximum_discharge_kw - max(
                    s.household_kw - s.solar_p10_kw, 0
                )
                kw = min(config.maximum_export_kw, available)
                if kw <= 0:
                    rejected.add("discharge_power_committed_to_house")
                    continue
                trial = plan | {i: kw * _hours(s)}

            candidate = simulate(slots, trial)
            refill = simulate(refill_slots, trial) if adjusted else candidate
            last = slots[max(trial)].end_utc
            full = next(
                (
                    p["end_utc"]
                    for p in refill["points"]
                    if last <= p["end_utc"] <= cutoff and p["recharge_target_met"]
                ),
                None,
            )
            if full is None:
                rejected.add("recharge_target_missed")
                continue
            # Only the P10 end balance may fall below its no-action baseline.
            # Extra grid use remains forbidden in every slot on all three paths.
            if not _safe(refill, refill_baseline) or (
                adjusted and not _safe(candidate, baseline, protect_terminal=False)
            ):
                rejected.add("insufficient_power_or_reserve")
                continue
            forecast = simulate(typical, trial)
            if not _safe(forecast, expected):
                rejected.add("insufficient_power_or_reserve")
                continue
            net = conservative_net = None
            if export_known:
                net = incremental_value(forecast, expected, typical, config)
                conservative_net = incremental_value(candidate, baseline, slots, config)
            if not vehicle.plugged_in:
                margin = config.minimum_margin_aud_per_export_kwh * trial[block.start]
                gains = [net - value, conservative_net - conservative_value]
                if adjusted:
                    blended_net = incremental_value(
                        refill, refill_baseline, refill_slots, config
                    )
                    gains.append(blended_net - blend_value)
                if min(gains) < margin:
                    rejected.add("export_margin_insufficient")
                    continue
                if adjusted:
                    blend_value = blended_net
                    result["adjusted_model_value_aud"] = blended_net
            plan, projected, model, value = trial, candidate, forecast, net
            conservative_value = conservative_net
            result["recharged_at_utc"] = full
            if adjusted:
                result["refill_basis"] = "adjusted_solar"

    if (
        plan
        and not vehicle.plugged_in
        and min(
            value, conservative_value, result.get("adjusted_model_value_aud", value)
        )
        < config.minimum_value_aud
    ):
        blockers.append("export_value_below_threshold")
    if not plan or blockers:
        blockers.extend(sorted(rejected))
        result.pop("recharged_at_utc", None)
        result.pop("adjusted_model_value_aud", None)
        return json_safe(result)
    if vehicle.plugged_in:
        direct = sum(
            min(
                config.charger_kw, max(0, slots[i].solar_p10_kw - slots[i].household_kw)
            )
            * _hours(slots[i])
            for i in plan
        )
        if direct > EPS:
            result["reasons"].append("direct_solar_preferred")
        result.update(
            direct_solar_ac_kwh=direct,
            battery_to_ev_ac_kwh=sum(plan.values()) - direct,
            ev_shortfall_ac_kwh=max(0, vehicle.required_ac_kwh - sum(plan.values())),
        )
    else:
        result["battery_wear_aud"] = incremental_wear_aud(model, expected, config)
    result.update(
        action="CHARGE_EV" if vehicle.plugged_in else "EXPORT_BATTERY",
        ev_ac_kwh=sum(plan.values()) if vehicle.plugged_in else 0.0,
        battery_export_kwh=0.0 if vehicle.plugged_in else sum(plan.values()),
        net_model_value_aud=value,
        p10_model_value_aud=conservative_value,
        p10_terminal_energy_kwh=projected["terminal_energy_kwh"],
        p10_terminal_shortfall_kwh=max(
            0, baseline["terminal_energy_kwh"] - projected["terminal_energy_kwh"]
        ),
        rejected_windows=sorted(rejected),
        minimum_energy_kwh=projected["minimum_energy_kwh"],
        avoided_curtailment_kwh=(
            expected["curtailed_solar_kwh"] - model["curtailed_solar_kwh"]
            if export_known
            else None
        ),
        extra_grid_import_kwh=max(
            0, projected["grid_import_kwh"] - baseline["grid_import_kwh"]
        ),
        windows=_windows(slots, plan),
    )
    # A later window is tentative until its own review. Only expose energy
    # from the first complete interval, even when several blocks are adjacent.
    start = result["next_interval_start_utc"]
    first = result["windows"][0]
    if first["start_utc"] == start and first["end_utc"] >= start + SAMPLE:
        if vehicle.plugged_in:
            result["next_ev_ac_kwh"] = config.charger_kw / 12
        else:
            result["next_export_kwh"] = sum(
                amount
                * min(
                    1,
                    (start + SAMPLE - slots[i].start_utc)
                    / (slots[i].end_utc - slots[i].start_utc),
                )
                for i, amount in plan.items()
                if start <= slots[i].start_utc < start + SAMPLE
            )
    return json_safe(result)


def _describe_surplus(
    result: dict,
    expected: dict,
    typical: list[ForecastSlot],
    deadline: datetime,
    config: HeadroomConfig,
) -> None:
    reasons = result["reasons"]
    total = sum(s.solar_p10_kw * _hours(s) for s in typical)
    first_full = next(
        (
            p["end_utc"]
            for p in expected["points"]
            if p["battery_energy_kwh"] >= config.capacity_kwh - EPS
        ),
        None,
    )
    # Storage is served before passive exports. Without an export limit only
    # the total surplus is known, not how it splits between sales and spill.
    export_known = config.maximum_export_kw > 0
    spill = expected["curtailed_solar_kwh"]
    excess = spill + expected["grid_export_kwh"]
    negative = sum(
        p["grid_export_kwh"]
        for s, p in zip(typical, expected["points"], strict=True)
        if s.export_aud_per_kwh < 0
    )
    result.update(
        solar_p50_kwh=total,
        baseline_full_at_utc=first_full,
        baseline_curtailment_kwh=spill if export_known else None,
        baseline_excess_kwh=excess,
        negative_feed_in_kwh=negative if export_known else None,
    )
    daily = result["daily_solar_kwh"]
    if (daily if daily is not None else total) >= config.strong_solar_kwh - EPS:
        reasons.append("strong_solar")
    if first_full and first_full <= deadline - timedelta(hours=2):
        reasons.append("battery_full_early")
    if export_known and spill > EPS:
        reasons.append("curtailment_expected")
    if export_known and negative > EPS:
        reasons.append("negative_feed_in")
    if excess <= EPS:
        result["blockers"].append("no_forecast_solar_overflow")
        return
    reasons.append("solar_exceeds_storage_and_load")


def _opportunities(
    slots: list[ForecastSlot],
    typical: list[ForecastSlot],
    config: HeadroomConfig,
    vehicle: Vehicle,
    morning_end_utc: datetime,
    result: dict,
) -> list[range]:
    reasons = result["reasons"]
    if vehicle.plugged_in:
        ready = (
            aware_datetime(vehicle.ready_by_utc).astimezone(UTC)
            if vehicle.ready_by_utc is not None
            else None
        )
        if ready and ready <= morning_end_utc:
            reasons.append("morning_departure")
        result.update(
            ev_required_ac_kwh=vehicle.required_ac_kwh,
            ready_by_utc=ready,
            ev_shortfall_ac_kwh=vehicle.required_ac_kwh,
        )
        blocks = _ev_blocks(slots, config, ready, morning_end_utc)
        if not blocks:
            result["blockers"].append("no_eligible_charging_window")
    else:
        reasons.append("ev_unplugged")
        blocks = [
            range(i, i + 1)
            for i, s in enumerate(slots)
            if result["next_interval_start_utc"] <= s.start_utc
            and s.end_utc <= morning_end_utc
            and s.export_aud_per_kwh > 0
            and typical[i].solar_p10_kw <= s.household_kw
        ]
        blocks.sort(key=lambda b: -slots[b.start].export_aud_per_kwh)
        if not blocks:
            result["blockers"].append("no_paid_morning_export_window")
    return blocks


def _ev_blocks(
    slots: list[ForecastSlot],
    config: HeadroomConfig,
    ready: datetime | None,
    morning_end: datetime,
) -> list[range]:
    direct, morning = [], []
    for block in _blocks(slots, config.minimum_session_minutes):
        end = slots[block[-1]].end_utc
        if ready and end > ready:
            break
        if all(
            slots[i].solar_p10_kw >= slots[i].household_kw + config.charger_kw
            for i in block
        ):
            direct.append(block)
        elif ready and end <= morning_end:
            morning.append(block)
    # When no departure was supplied, never presume a need to cycle the battery.
    direct.sort(
        key=lambda block: sum(
            slots[i].export_aud_per_kwh * _hours(slots[i]) for i in block
        )
    )
    return direct + morning


def _safe(candidate: dict, baseline: dict, *, protect_terminal: bool = True) -> bool:
    return (
        candidate["feasible"]
        and (
            not protect_terminal
            or candidate["terminal_energy_kwh"] >= baseline["terminal_energy_kwh"] - EPS
        )
        and all(
            p["grid_import_kwh"] <= b["grid_import_kwh"] + EPS
            for p, b in zip(candidate["points"], baseline["points"], strict=True)
        )
    )
