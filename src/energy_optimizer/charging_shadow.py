"""Project one already collected packet into advisory-only charging advice.

The ledger counts proposed blocks in this process, never actual purchases.
A missing interval is not a zero forecast or evidence of continuous telemetry.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import isclose, isfinite

from energy_optimizer.charging import (
    LOCAL,
    SLOT,
    Frame,
    Interval,
    Ledger,
    Limits,
    Vehicle,
    plan_charging,
)
from energy_optimizer.solar_guard import SolarPair
from energy_optimizer.solar_headroom_replay import (
    VehicleChargeTarget,
    _amber_intervals,
    _current_issues,
    _target_observation,
)
from energy_optimizer.timestamps import aware_datetime, json_safe, native_json

_LIMITS = Limits(exceptional_budget_aud=3.50)
_FLAGS = dict(no_command_issued=True, execution_ready=False, hypothetical_ledger=True)


def _utc(value: datetime | str) -> datetime:
    return aware_datetime(value).astimezone(UTC)


def _number(value: object) -> float:
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError("Invalid reading")
    return float(value)


def evening_protection(observation: dict | None, morning: datetime) -> datetime | None:
    """Recover only the previous evening's solar veto, independent of EV status."""
    local = morning.astimezone(LOCAL)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if not observation:
        return None
    try:
        seen = _utc(observation["observed_at_utc"])
        slot = _utc(observation["slot_utc"])
        if not (
            midnight - timedelta(hours=8) <= slot <= seen < midnight
            and seen - slot < SLOT
            and observation["solar_is_healthy"] is True
            and observation.get("reprocessed_at_utc") is None
        ):
            return None
        for when in ("today", "tomorrow"):
            summary = native_json(observation[f"solcast_{when}_kwh_json"])
            if summary.get("interval_issues") or not (
                0 <= _number(summary["estimate_kwh"]) < _LIMITS.low_solar_kwh
            ):
                return None
        return midnight.replace(hour=7).astimezone(UTC)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None


def _index(
    rows: list, *, amber: bool = False, load: bool = False
) -> dict[datetime, dict]:
    """Index bounded aligned records. Reject overlaps and nonchronological rows."""
    if not isinstance(rows, list) or len(rows) > 600:
        raise ValueError("Unverified forecast series")
    index = {}
    previous = None
    for row in rows:
        start = _utc(row["start_time" if amber else "period_start_utc"])
        end = _utc(row["end_time" if amber else "period_end_utc"])
        if (
            start.minute % 5
            or start.second
            or start.microsecond
            or end - start not in (SLOT, 6 * SLOT)
            or (load and end - start != SLOT)
            or (previous is not None and start < previous)
        ):
            raise ValueError("Invalid interval")
        previous = end
        while start < end:
            index[start] = row
            start += SLOT
    return index


def _vehicle(obs: dict, at: datetime, target: VehicleChargeTarget | None) -> Vehicle:
    plugged = obs["ev_plugged_in"]
    home = obs["ev_at_home"]
    if not (
        type(plugged) is bool
        and type(home) is bool
        and obs["ev_vehicle_online"] is True
        and obs["ev_telemetry_fresh"] is True
        and obs["ev_charging_active"] is False
        and not _current_issues(obs, at, 7, has_target=target is not None)
    ):
        raise ValueError("Unverified vehicle")
    if plugged and target is not None:
        issues = []
        obs = _target_observation(
            obs,
            target,
            {},
            [],
            issues,
            created=at,
            timezone_name=LOCAL.key,
            charger_kw=7,
        )
        if issues not in (
            [],
            ["vehicle_target_reached"],
            ["vehicle_target_budget_exhausted"],
        ):
            raise ValueError("Unverified vehicle target")
    need = _number(obs["ev_energy_required_kwh"]) if plugged else 0
    return Vehicle(plugged, home, True, True, need)


def _frame(
    obs: dict,
    run: dict,
    at: datetime,
    stamp: datetime,
    target: VehicleChargeTarget | None,
) -> Frame:
    observed = _utc(obs["observed_at_utc"])
    issued = _utc(run["created_at_utc"])
    if not (
        obs["price_is_healthy"] is True
        and obs["solar_is_healthy"] is True
        and run["forecast_type"] == "baseline_household_load"
        and native_json(run["metadata_json"])["alignment_version"] == "full_5m_v1"
        and timedelta(0) <= at - issued <= 8 * SLOT
    ):
        raise ValueError("Unverified inputs")
    vehicle = _vehicle(obs, at, target)
    energy = _number(obs["battery_energy_estimate_kwh"])
    if not isclose(
        energy,
        _number(obs["battery_soc_percent"]) * _LIMITS.capacity / 100,
        abs_tol=0.001,
    ):
        raise ValueError("Inconsistent energy")
    obs, _ = _amber_intervals(obs)
    imports = _index(obs["amber_import_forecast_json"], amber=True)
    exports = _index(obs["amber_export_forecast_json"], amber=True)
    buy = _number(obs["amber_import_price_per_kwh"])
    sell = _number(obs["amber_export_price_per_kwh"])
    # Amber's current rate and its forecast for the same period can differ.
    # Require period coverage, but only price future slots from the forecast.
    for rows in (imports, exports):
        _number(rows[stamp]["per_kwh"])
    load = _index(run["points"], load=True)
    today = native_json(obs["solcast_today_kwh_json"])
    tomorrow = native_json(obs.get("solcast_tomorrow_kwh_json")) or {}
    if today.get("interval_issues"):
        raise ValueError("Invalid solar forecast")
    solar = _index(today["intervals"])
    next_solar = (
        _index(tomorrow.get("intervals", []))
        if not tomorrow.get("interval_issues")
        else {}
    )
    pair = None
    if (
        today.get("estimate_kwh") is not None
        and tomorrow.get("estimate_kwh") is not None
    ):
        pair = SolarPair(
            observed,
            _number(today["estimate_kwh"]),
            _number(tomorrow["estimate_kwh"]),
            True,
        )
    local = stamp.astimezone(LOCAL)
    deadline = local.replace(hour=16, minute=0).astimezone(UTC)
    horizon = min(deadline + timedelta(hours=13), stamp + timedelta(days=1))
    slots = []
    cursor = stamp + SLOT
    while cursor < horizon:
        sun = solar if cursor.astimezone(LOCAL).date() == local.date() else next_solar
        if cursor not in sun or cursor not in load:
            if cursor < deadline and local.hour >= 9:
                raise ValueError("Missing forecast coverage")
            break
        point = load[cursor]
        if point["unit"] != "W":
            raise ValueError("Unverified demand unit")
        slots.append(
            Interval(
                cursor,
                _number(sun[cursor]["estimate_kw"]),
                _number(sun[cursor]["estimate10_kw"]),
                _number(point["expected_value"]) / 1000,
                imports.get(cursor, {}).get("per_kwh"),
                exports.get(cursor, {}).get("per_kwh"),
            )
        )
        cursor += SLOT
    return Frame(
        at,
        observed,
        issued,
        stamp + SLOT,
        energy,
        _number(obs["pv_power_w"]) / 1000,
        _number(obs["house_consumption_w"]) / 1000,
        buy,
        sell,
        True,
        tuple(slots),
        vehicle=vehicle,
        solar_pair=pair,
    )


def charging_snapshot(
    *,
    observation: dict,
    forecast: dict,
    created_at: datetime,
    ledger: Ledger | None,
    vehicle_target: VehicleChargeTarget | None = None,
) -> tuple[dict, Ledger | None]:
    """Return a redacted summary and a proposed in-memory ledger after this slot."""
    try:
        at = _utc(created_at)
        stamp = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
        current = ledger or Ledger(at.astimezone(LOCAL).date())
        frame = _frame(observation, forecast, at, stamp, vehicle_target)
        if current.last_slot_utc is not None and current.last_slot_utc + SLOT < stamp:
            current = replace(current, history=())
        tip = plan_charging(frame, current, _LIMITS)
        if tip.action == "BLOCKED":
            return dict(_FLAGS, action="BLOCKED", reasons=list(tip.reasons)), ledger
        summary = dict(
            _FLAGS,
            action=tip.action,
            reasons=tip.reasons,
            valid_until_utc=tip.valid_until_utc,
            projected_soc_pct=tip.projected_soc_pct,
            reserve_kwh=tip.reserve_kwh,
            ev_ac_kwh=tip.ev_ac_kwh,
            battery_ac_kwh=tip.battery_ac_kwh,
            cost_aud=tip.cost_aud,
            exceptional_spend_aud=tip.exceptional_spend_aud,
            credit_aud=tip.credit_aud,
            additional_import_kwh=tip.additional_import_kwh,
            solar_risks=tip.solar_risks,
            warnings=tip.warnings,
            brought_forward=tip.brought_forward,
        )
        return json_safe(summary), tip.ledger
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return (
            dict(_FLAGS, action="BLOCKED", reasons=["unverified_charging_inputs"]),
            ledger,
        )
