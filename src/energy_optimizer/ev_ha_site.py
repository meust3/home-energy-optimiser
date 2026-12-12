"""Offline validation of a single station, its vehicle and site at dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING

from energy_optimizer import entity_ids as ids
from energy_optimizer.ev_session import FRESH, LOCAL, MAX_KW, Feedback
from energy_optimizer.solar_headroom import SAMPLE
from energy_optimizer.timestamps import aware_datetime

if TYPE_CHECKING:
    from energy_optimizer.home_assistant_app import HomeAssistantAppOptions

_HELPERS = {
    "input_boolean.fast_export",
    "input_boolean.price_limited_charge_owned",
    "input_boolean.price_limited_charge_fault",
}
_FAST_CHARGE = "switch.outside_back_goodwe_inverter_fast_charging_switch"
_EMS = "select.outside_back_goodwe_inverter_ems_mode"
_SITE = {
    ids.GOODWE_HOUSE_CONSUMPTION,
    ids.GOODWE_PV_POWER,
    ids.GOODWE_BATTERY_SOC,
    _FAST_CHARGE,
    _EMS,
}
_AC_LIMIT_W = 9999
_ERRORS = (KeyError, ValueError, TypeError, OverflowError)


def _recent(now: datetime, source: datetime, maximum: timedelta) -> bool:
    return timedelta(0) <= now - source <= maximum


def _number(value: object) -> float:
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError("Invalid plan amount")
    return float(value)


@dataclass(frozen=True, slots=True)
class _Reading:
    value: str
    unit: str | None
    reported: datetime

    def amount(self, unit: str) -> float:
        result = float(self.value)
        if self.unit != unit or not isfinite(result) or result < 0:
            raise ValueError("Invalid measurement")
        return result

    def watts(self) -> float:
        return self.amount("kW") * 1000 if self.unit == "kW" else self.amount("W")


class SiteEvidence:
    """Cache only selected fields. Replace a bad report with missing evidence."""

    def __init__(self, options: HomeAssistantAppOptions):
        prefix = options.ev_chart_charger_prefix
        name = prefix.removeprefix("sensor.")
        self._power = f"{prefix}_charging_power"
        self._plug = f"{prefix}_plug"
        self._status = f"{prefix}_status"
        self._switch = options.ev_guard_charger_switch
        self._limit = f"number.{name}_output_power_limit"
        self._automatic = f"switch.{name}_plug_and_charge"
        self._mode = f"select.{name}_charge_mode"
        self._location = options.ev_location_entity.strip()
        self._home = options.ev_home_state.strip().casefold()
        self._runtime_soc = options.goodwe_soc_timestamp_enabled
        self._charging = options.ev_charging_entity.strip()
        self._online = options.ev_online_entity.strip()
        self._connected = options.ev_plugged_entity.strip()
        self._level = options.ev_soc_entity.strip()
        self._updated = options.ev_telemetry_updated_entity.strip()
        self._vehicle_age = timedelta(seconds=options.ev_telemetry_stale_seconds)
        self._target = options.ev_target_percent
        self._discharge_w = options.shadow_max_discharge_power_w
        self._charger_kw = options.solar_headroom_charger_kw
        self._efficiency = options.shadow_discharge_efficiency
        self._max_pv = options.maximum_plausible_pv_power_w
        self._station = {
            self._power,
            self._plug,
            self._status,
            self._switch,
            self._limit,
            self._automatic,
            self._mode,
        }
        self._vehicle = {
            self._online,
            self._connected,
            self._charging,
            self._level,
            self._location,
            self._updated,
        }
        self._readings: dict[str, _Reading] = {}
        # The caller supplies current snapshots. Stable settings may have
        # been unchanged for days. Vehicle fields share their configured
        # telemetry clock (ev.parse_vehicle_telemetry). GoodWe SOC may only
        # share the inverter frame clock when explicitly configured.
        self._unchanged = (
            _HELPERS
            | {_FAST_CHARGE, _EMS, self._mode, self._automatic, self._limit}
            | (self._vehicle - {self._updated})
        )
        if self._runtime_soc:
            self._unchanged.add(ids.GOODWE_BATTERY_SOC)

    @property
    def watched(self) -> set[str]:
        clock = {ids.GOODWE_TIMESTAMP} if self._runtime_soc else set()
        return (self._station | self._vehicle | _SITE | _HELPERS | clock) - {""}

    def update(self, state: dict) -> None:
        entity = state.get("entity_id")
        if not isinstance(entity, str) or entity not in self.watched:
            return
        self._readings.pop(entity, None)
        try:
            raw = state["state"]
            attrs = state.get("attributes", {})
            if not isinstance(raw, str) or not isinstance(attrs, dict):
                return
            value = raw.strip().lower()
            if value in {"", "unknown", "unavailable", "none"}:
                return
            if entity == self._location:
                value = "home" if raw.strip().casefold() == self._home else "away"
            unit = attrs.get("unit_of_measurement")
            if unit is not None and not isinstance(unit, str):
                return
            # The GoodWe runtime clock changes with each frame. Its receipt
            # must refer to that update, even if HA later re-reports it.
            if entity == ids.GOODWE_TIMESTAMP:
                reported = aware_datetime(state["last_updated"])
            else:
                reported = aware_datetime(state["last_reported"])
            if entity in (ids.GOODWE_TIMESTAMP, self._updated):
                value = raw
            self._readings[entity] = _Reading(value, unit, reported.astimezone(UTC))
        except _ERRORS:
            return

    def _read(self, entity: str, now: datetime) -> _Reading:
        reading = self._readings[entity]
        # SEMS power and plug/switch/status have different sources. Require
        # each individual dynamic report rather than borrowing freshness.
        age = self._vehicle_age if entity == self._updated else FRESH
        if reading.reported > now or (
            entity not in self._unchanged and not _recent(now, reading.reported, age)
        ):
            raise ValueError("Stale or future evidence")
        return reading

    def feedback(self, now: datetime) -> Feedback | None:
        """Use the actual power report time even when a later switch event arrives."""
        try:
            power = self._read(self._power, now)
            plug = self._read(self._plug, now).value
            switch = self._read(self._switch, now).value
            watts = power.watts()
            if (
                plug not in {"connected", "disconnected"}
                or switch not in {"on", "off"}
                or not isfinite(watts)
            ):
                return None
            return Feedback(power.reported, plug == "connected", switch == "on", watts)
        except _ERRORS:
            return None

    def start_blocker(self, now: datetime, plan: dict) -> str | None:
        return self._blocker(now, plan, running=False)

    def running_blocker(self, now: datetime, plan: dict) -> str | None:
        return self._blocker(now, plan, running=True)

    def pending_blocker(self, now: datetime, plan: dict) -> str | None:
        return self._blocker(now, plan, running=True, pending=True)

    def periodic_blocker(
        self, now: datetime, plan: dict, *, until: datetime | None, pending: bool
    ) -> str | None:
        """Monitor an owned interval only. Never use this check to start or renew."""
        if not (
            isinstance(until, datetime)
            and until.utcoffset() is not None
            and now.utcoffset() is not None
            and until.minute % 5 == until.second == until.microsecond == 0
            and timedelta(0) < until - now <= SAMPLE
        ):
            return "owned_interval_invalid"
        return self._blocker(
            now, plan, running=True, pending=pending, remaining=until - now
        )

    def confirmed_evidence(self, now: datetime, plan: dict) -> dict:
        """A fresh, measured charging frame for in-memory re-evaluation only."""
        if self.running_blocker(now, plan):
            return {}
        return {
            "battery_soc_percent": self._read(ids.GOODWE_BATTERY_SOC, now).amount("%"),
            "pv_power_w": self._read(ids.GOODWE_PV_POWER, now).watts(),
            "house_consumption_w": self._read(
                ids.GOODWE_HOUSE_CONSUMPTION, now
            ).watts(),
            "ev_power_w": self._read(self._power, now).watts(),
            "ev_soc_percent": self._read(self._level, now).amount("%"),
            "ev_telemetry_updated_at_utc": aware_datetime(
                self._read(self._updated, now).value
            ),
            "reported_at_utc": self._read(self._power, now).reported,
        }

    def _blocker(
        self,
        now: datetime,
        plan: dict,
        *,
        running: bool,
        pending: bool = False,
        remaining: timedelta = SAMPLE,
    ) -> str | None:
        sample = self.feedback(now)
        if (
            not sample
            or not sample.plugged
            or (
                not pending
                and (sample.switch_on != running or (sample.power_w > 0) != running)
            )
        ):
            return "charger_feedback_invalid"
        try:
            kw = _number(plan["assumptions"]["charger_kw"])
            limit = self._read(self._limit, now).amount("kW")
            if not (
                0 < limit <= kw == self._charger_kw <= MAX_KW
                and sample.power_w <= limit * 1000
            ):
                return "charger_limit_invalid"
            allowed = {"charging" if running else "available"}
            if pending:
                allowed.add("available")
            if (
                self._read(self._status, now).value not in allowed
                or self._read(self._automatic, now).value != "off"
                or self._read(self._mode, now).value != "fast"
            ):
                return "charger_mode_conflict"
            if (
                any(
                    self._read(key, now).value != "off"
                    for key in _HELPERS | {_FAST_CHARGE}
                )
                or self._read(_EMS, now).value != "auto"
            ):
                return "site_control_conflict"
            target = _number(plan["ev_target_percent"])
            if not self._vehicle_ready(now, target, running):
                return "vehicle_not_ready"
            return self._battery_blocker(
                now, plan, sample.power_w, kw, pending, remaining
            )
        except _ERRORS:
            return "site_evidence_invalid"

    def _vehicle_ready(self, now: datetime, target: float, running: bool) -> bool:
        updated = aware_datetime(self._read(self._updated, now).value)
        return (
            _recent(now, updated, self._vehicle_age)
            and self._read(self._location, now).value == "home"
            and self._read(self._online, now).value == "on"
            and self._read(self._connected, now).value == "on"
            and self._read(self._charging, now).value
            in ({"on", "off"} if running else {"off"})
            and self._read(self._level, now).amount("%") < target == self._target <= 100
        )

    def _battery_blocker(
        self,
        now: datetime,
        plan: dict,
        measured_w: float,
        kw: float,
        pending: bool,
        remaining: timedelta,
    ) -> str | None:
        if self._runtime_soc:
            clock = datetime.fromisoformat(self._read(ids.GOODWE_TIMESTAMP, now).value)
            if clock.tzinfo is None:
                clock = clock.replace(tzinfo=LOCAL)
            if not _recent(now, clock, FRESH):
                return "inverter_clock_invalid"
        soc = self._read(ids.GOODWE_BATTERY_SOC, now).amount("%")
        house = self._read(ids.GOODWE_HOUSE_CONSUMPTION, now).watts()
        pv = self._read(ids.GOODWE_PV_POWER, now).watts()
        if soc > 100 or pv > self._max_pv or house < measured_w:
            return "site_power_inconsistent"
        # House already includes the EV when renewing. Allow for the full
        # modelled draw even when the charger is temporarily throttled.
        load_w = house - measured_w + kw * 1000
        if pending and measured_w == 0:
            # The meter can see charging before SEMS. Check the actual total
            # without counting the EV twice. No renewal is allowed in this phase.
            load_w = max(house, kw * 1000)
        discharge_w = max(0.0, load_w - pv)
        if (
            load_w > _AC_LIMIT_W
            or not discharge_w <= self._discharge_w <= _AC_LIMIT_W
            or self._discharge_w <= 0
        ):
            return "site_power_limit"
        assumptions = plan["assumptions"]
        capacity = _number(assumptions["capacity_kwh"])
        efficiency = _number(assumptions["discharge_efficiency"])
        reserve = _number(plan["reserve_kwh"])
        # Recheck the same household cover as the planner against live SOC.
        # The takeover requirement already includes the static floor.
        morning = _number(plan["morning_required_kwh"])
        if (
            not 0 <= reserve < capacity
            or not 0 <= morning < capacity
            or not 0 < efficiency <= 1
            or not 0 < self._efficiency <= 1
        ):
            return "battery_assumptions_invalid"
        if plan.get("two_low_solar_days") is True:
            # Preserve the full household draw on top of the higher floor.
            household = _number(plan["household_draw_kwh"])
            if household < 0:
                return "battery_assumptions_invalid"
            reserve = max(reserve, 0.20 * capacity)
            morning = max(morning, 0.20 * capacity + household)
        # A whole block above the fixed floor is always required. During
        # periodic checks the elapsed draw has already reduced live SOC.
        draw_per_second = discharge_w / 3_600_000 / min(efficiency, self._efficiency)
        required = max(
            reserve + draw_per_second * SAMPLE.total_seconds(),
            morning + draw_per_second * remaining.total_seconds(),
        )
        if capacity * soc / 100 < required:
            return "battery_reserve_insufficient"
        return None
