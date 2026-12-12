"""Five-minute Brisbane charging advice. Pure modelling, no device interface."""

from dataclasses import astuple, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from energy_optimizer.solar_guard import (
    Discretionary,
    Reading,
    SolarPair,
    constrain,
    deterioration,
)

LOCAL = ZoneInfo("Australia/Brisbane")
SLOT = timedelta(minutes=5)
EPS = 1e-9


@dataclass(frozen=True)
class Limits:
    """Simulation assumptions only. All energy limits are in kWh."""

    capacity: float = 40
    floor: float = 2
    charge_kw: float = 9.999
    discharge_kw: float = 8.5
    grid_charge_kw: float = 7
    site_kw: float = 10
    charge_efficiency: float = 0.95
    discharge_efficiency: float = 0.95
    wear_per_dc_kwh: float = 0.08
    budget_aud: float = 2.50
    volume: float = 30
    low_solar_kwh: float = 40
    protected_soc_pct: float = 20
    exceptional_budget_aud: float = 2.50
    severe_soc_pct: float = 10

    def __post_init__(self) -> None:
        if not (
            all(_number(x) and x >= 0 for x in astuple(self))
            and self.floor < 0.85 * self.capacity
            and 0 < self.charge_efficiency <= 1
            and 0 < self.discharge_efficiency <= 1
            and self.budget_aud <= 2.50
            and 2.50 <= self.exceptional_budget_aud <= 3.50
            and self.severe_soc_pct <= 10
            and (self.exceptional_budget_aud == 2.50 or self.budget_aud == 2.50)
            and self.volume <= 30
            and self.grid_charge_kw <= 7
            and self.site_kw <= 10
            and self.protected_soc_pct <= 100
        ):
            raise ValueError("Invalid charging limits or approved cap exceeded")


@dataclass(frozen=True)
class Interval:
    start_utc: datetime
    solar_p50_kw: float
    solar_p10_kw: float
    demand_kw: float
    import_rate: float | None
    export_rate: float | None


@dataclass(frozen=True)
class Vehicle:
    plugged: bool
    home: bool
    idle: bool
    fresh: bool
    target_remaining_ac_kwh: float
    pending: bool = False
    manual: bool = False


@dataclass(frozen=True)
class ConcurrentCapacity:
    """Verified incremental grid import available for this slot, including bypass."""

    observed_at_utc: datetime
    ev_kw: float
    max_extra_import_kw: float
    verified: bool


@dataclass(frozen=True)
class MorningNeed:
    """Additional EV AC energy expected to come from storage later this morning."""

    observed_at_utc: datetime
    expected_ev_ac_kwh: float
    verified: bool


@dataclass(frozen=True)
class Frame:
    at_utc: datetime
    observed_at_utc: datetime
    issued_at_utc: datetime
    quote_end_utc: datetime
    battery_kwh: float
    solar_kw: float
    site_kw: float
    import_rate: float
    export_rate: float
    healthy: bool
    intervals: tuple[Interval, ...]
    vehicle: Vehicle | None = None
    manual: bool = False
    solar_pair: SolarPair | None = None
    household_kw: float | None = None
    discretionary: Discretionary | None = None
    concurrent: ConcurrentCapacity | None = None
    morning_need: MorningNeed | None = None


@dataclass(frozen=True)
class Ledger:
    day: date
    spent_aud: float = 0
    imported_kwh: float = 0
    armed: bool = False
    last_slot_utc: datetime | None = None
    protect_until_utc: datetime | None = None
    history: tuple[Reading, ...] = ()

    def for_day(self, day: date) -> "Ledger":
        if day < self.day:
            raise ValueError("Cannot reset the charging ledger backwards")
        if day == self.day:
            return self
        end = self.protect_until_utc
        if end is not None and end.astimezone(LOCAL).date() < day:
            end = None
        return Ledger(day, protect_until_utc=end)


@dataclass(frozen=True)
class Advice:
    action: str
    reasons: tuple[str, ...]
    ledger: Ledger
    valid_until_utc: datetime | None = None
    projected_soc_pct: float | None = None
    battery_ac_kwh: float = 0
    ev_ac_kwh: float = 0
    additional_import_kwh: float = 0
    cost_aud: float = 0
    exceptional_spend_aud: float = 0
    concurrent_recovery: bool = False
    later_ev_reserve_kwh: float = 0
    credit_aud: float = 0
    net_battery_value_aud: float | None = None
    warnings: tuple[str, ...] = ()
    brought_forward: bool = False
    solar_risks: tuple[str, ...] = ()
    reserve_kwh: float | None = None
    discretionary: Discretionary | None = None
    no_command_issued: bool = True
    execution_ready: bool = False


@dataclass(frozen=True)
class _Flow:
    stored: float
    bought: float = 0
    sold: float = 0
    discharged: float = 0


def _step(energy: float, net: float, limits: Limits, hours: float = 1 / 12) -> _Flow:
    """One self-consumption step. Net is solar less site demand in AC kWh."""
    if net >= 0:
        used = min(
            net,
            limits.charge_kw * hours,
            (limits.capacity - energy) / limits.charge_efficiency,
        )
        return _Flow(energy + used * limits.charge_efficiency, sold=net - used)
    supplied = min(
        -net,
        limits.discharge_kw * hours,
        max(0, energy - limits.floor) * limits.discharge_efficiency,
    )
    dc = supplied / limits.discharge_efficiency
    return _Flow(energy - dc, bought=-net - supplied, discharged=dc)


def _net(slot: Interval, deadline: datetime) -> float:
    solar = 0.9 * slot.solar_p50_kw + 0.1 * slot.solar_p10_kw
    demand = slot.demand_kw * (1.2 if slot.start_utc < deadline else 1)
    return (solar - demand) / 12


def _headroom(net: float, hours: float, limits: Limits) -> float:
    return max(
        0,
        min(
            limits.grid_charge_kw * hours,
            limits.charge_kw * hours - max(net, 0),
            limits.site_kw * hours - max(0, -net),
        ),
    )


def _future_value(
    before: float, after: float, frame: Frame, deadline: datetime, limits: Limits
) -> float:
    """Value incremental imports avoided, export changes and DC wear until 5am."""
    value = 0.0
    priced = True
    horizon = deadline + timedelta(hours=13)
    if frame.at_utc < deadline - timedelta(hours=11):
        horizon -= timedelta(days=1)
    for s in frame.intervals:
        if s.start_utc >= horizon or abs(before - after) < EPS:
            break
        net = _net(s, deadline)
        a = _step(before, net, limits)
        b = _step(after, net, limits)
        if s.import_rate is None or s.export_rate is None:
            priced = False
        if priced:
            value += (a.bought - b.bought) * s.import_rate + (
                b.sold - a.sold
            ) * s.export_rate
        value += (a.discharged - b.discharged) * limits.wear_per_dc_kwh
        before, after = a.stored, b.stored
    if frame.import_rate < 0:
        # Reserve wear for any extra energy still stored at the horizon.
        value -= max(0, after - before) * limits.wear_per_dc_kwh
    return value


def _number(n: object) -> bool:
    try:
        return type(n) in (float, int) and isfinite(n)
    except OverflowError:
        return False


def _aware(t: datetime) -> bool:
    return isinstance(t, datetime) and t.utcoffset() is not None


def validate_solar_history(ledger: Ledger) -> None:
    end = ledger.protect_until_utc
    if end is not None:
        if not isinstance(end, datetime) or end.utcoffset() is None:
            raise ValueError("Invalid opening protection timestamp")
        end = end.astimezone(LOCAL)
        if end.time() != time(7) or (end.date() - ledger.day).days not in (0, 1):
            raise ValueError("Invalid opening protection window")
    if not isinstance(ledger.history, tuple) or len(ledger.history) > 7:
        raise ValueError("Invalid opening history")
    previous = None
    for reading in ledger.history:
        if (
            not isinstance(reading, Reading)
            or not isinstance(reading.slot_utc, datetime)
            or reading.slot_utc.utcoffset() is None
        ):
            raise ValueError("Invalid opening reading")
        local = reading.slot_utc.astimezone(LOCAL)
        remaining = (local.replace(hour=16, minute=0) - local) // SLOT - 1
        if (
            ledger.last_slot_utc is None
            or local > ledger.last_slot_utc
            or (previous is not None and local <= previous)
            or local.date() != ledger.day
            or local
            != local.replace(minute=local.minute // 5 * 5, second=0, microsecond=0)
            or not 9 <= local.hour < 16
            or not isinstance(reading.forecast_kw, tuple)
            or len(reading.forecast_kw) != remaining
        ):
            raise ValueError("Invalid opening history timeline")
        powers = (reading.solar_kw, *reading.forecast_kw)
        if reading.household_kw is not None:
            powers += (reading.household_kw,)
        if reading.next_demand_kw is not None:
            powers += (reading.next_demand_kw,)
        if any(not _number(x) or x < 0 for x in powers):
            raise ValueError("Invalid opening history power")
        previous = local


def _issue(
    f: Frame, ledger: Ledger, limits: Limits, stamp: datetime, deadline: datetime
) -> str | None:
    at = f.at_utc
    day = at.astimezone(LOCAL).date()
    last = ledger.last_slot_utc
    if (
        type(ledger.day) is not date
        or ledger.day > day
        or type(ledger.armed) is not bool
        or not all(
            _number(x) and x >= 0 for x in (ledger.imported_kwh, ledger.spent_aud)
        )
        or (
            last is not None
            and (
                not _aware(last)
                or last >= stamp
                or last.astimezone(LOCAL).date() != ledger.day
            )
        )
    ):
        return "invalid_or_repeated_ledger"
    try:
        validate_solar_history(ledger)
    except ValueError:
        return "invalid_solar_history"
    if f.manual is not False:
        return "manual_override"
    need = f.morning_need
    if need is not None and not (
        isinstance(need, MorningNeed)
        and need.verified is True
        and _aware(need.observed_at_utc)
        and timedelta(0) <= at - need.observed_at_utc <= SLOT
        and _number(need.expected_ev_ac_kwh)
        and need.expected_ev_ac_kwh >= 0
    ):
        return "unverified_morning_need"
    if f.discretionary is not None and (
        not isinstance(f.discretionary, Discretionary)
        or not all(_number(value) and value >= 0 for value in astuple(f.discretionary))
        or f.discretionary.reserve_kwh > limits.capacity
    ):
        return "invalid_discretionary_proposal"
    car = f.vehicle
    if car is not None:
        if (
            not isinstance(car, Vehicle)
            or not all(
                type(x) is bool
                for x in (
                    car.plugged,
                    car.home,
                    car.idle,
                    car.fresh,
                    car.pending,
                    car.manual,
                )
            )
            or not _number(car.target_remaining_ac_kwh)
            or car.target_remaining_ac_kwh < 0
            or (car.plugged and not car.home)
        ):
            return "invalid_vehicle"
        if (
            car.manual
            or car.pending
            or not car.fresh
            or (not car.idle and f.concurrent is None)
        ):
            return "vehicle_busy_or_unverified"
    if f.healthy is not True or not all(
        _aware(t) for t in (f.observed_at_utc, f.issued_at_utc, f.quote_end_utc)
    ):
        return "unverified_inputs"
    if not (
        stamp <= f.observed_at_utc <= at
        and at < f.quote_end_utc <= stamp + 6 * SLOT
        and timedelta(0) <= at - f.issued_at_utc <= 8 * SLOT
    ):
        return "stale_or_future_inputs"
    if (
        not all(
            _number(x)
            for x in (
                f.battery_kwh,
                f.solar_kw,
                f.site_kw,
                f.import_rate,
                f.export_rate,
            )
        )
        or not limits.floor <= f.battery_kwh <= limits.capacity
        or (
            f.household_kw is not None
            and (not _number(f.household_kw) or not 0 <= f.household_kw <= f.site_kw)
        )
        or min(f.solar_kw, f.site_kw) < 0
    ):
        return "invalid_meter"
    if f.concurrent is not None:
        proof = f.concurrent
        if not (
            car is not None
            and car.plugged
            and car.home
            and not car.idle
            and isinstance(proof, ConcurrentCapacity)
            and proof.verified is True
            and _aware(proof.observed_at_utc)
            and stamp <= proof.observed_at_utc <= at
            and at - proof.observed_at_utc <= timedelta(minutes=1)
            and at - f.observed_at_utc <= timedelta(minutes=1)
            and _number(proof.ev_kw)
            and 0 < proof.ev_kw <= min(7, f.site_kw)
            and (
                f.household_kw is None
                or f.household_kw + proof.ev_kw <= f.site_kw + EPS
            )
            and _number(proof.max_extra_import_kw)
            and 0 <= proof.max_extra_import_kw <= limits.site_kw
            and (10 <= at.astimezone(LOCAL).hour < 16 or f.import_rate < 0)
        ):
            return "unverified_concurrent_capacity"
    cursor = stamp + SLOT
    if not isinstance(f.intervals, tuple) or len(f.intervals) > 288:
        return "invalid_forecast"
    for s in f.intervals:
        if (
            not isinstance(s, Interval)
            or not _aware(s.start_utc)
            or s.start_utc != cursor
            or not all(
                _number(x) for x in (s.solar_p10_kw, s.solar_p50_kw, s.demand_kw)
            )
            or not 0 <= s.solar_p10_kw <= s.solar_p50_kw
            or s.demand_kw < 0
            or any(
                not _number(x) and (x is not None or cursor < deadline)
                for x in (s.import_rate, s.export_rate)
            )
        ):
            return "invalid_or_incomplete_forecast"
        cursor += SLOT
    if 10 <= at.astimezone(LOCAL).hour < 16 and cursor < deadline:
        return "forecast_gap_to_deadline"
    return None


def _import_allowance(
    frame: Frame, ledger: Ledger, limits: Limits, hours: float
) -> float:
    """Count both battery charging and the site load diverted to the grid."""
    remaining = limits.volume - ledger.imported_kwh
    if frame.concurrent is None:
        return remaining
    return min(remaining, frame.concurrent.max_extra_import_kw * hours)


def _harvest(
    f: Frame, ledger: Ledger, limits: Limits, until: datetime, pct: float | None
) -> Advice:
    """Give a new EV request priority. Only share verified running capacity."""
    car = f.vehicle
    if car is None or car.fresh is not True:
        return Advice("BLOCKED", ("unverified_vehicle",), ledger)
    local = f.at_utc.astimezone(LOCAL)
    if local.hour == 7 and local.minute < 5:
        return Advice("HOLD", ("morning_cutoff",), ledger, until, pct)
    if until - f.at_utc < timedelta(minutes=1):
        return Advice("HOLD", ("short_negative_quote",), ledger, until, pct)
    hours = (until - f.at_utc).total_seconds() / 3600
    wants_ev = car.idle and car.plugged and car.target_remaining_ac_kwh > 0
    if wants_ev:
        # End this advice at the target. Later PV cannot offset earlier imports.
        hours = min(hours, car.target_remaining_ac_kwh / 7)
        until = f.at_utc.astimezone(UTC) + timedelta(hours=hours)
    net = (f.solar_kw - f.site_kw) * hours
    before = _step(f.battery_kwh, net, limits, hours)
    ev = 0.0
    if wants_ev:
        if net + limits.site_kw * hours < 7 * hours - EPS:
            return Advice("HOLD", ("ev_requires_site_headroom",), ledger, until, pct)
        ev = 7 * hours
    # Suppress discharge while harvesting. Count incremental grid import only,
    # including house supply if the battery would otherwise be discharging.
    added = max(0, ev - net) - before.bought
    allowance = _import_allowance(f, ledger, limits, hours)
    if added > allowance + EPS:
        reason = (
            "daily_limit"
            if added + ledger.imported_kwh > limits.volume + EPS
            else "concurrent_capacity_exhausted"
        )
        return Advice("HOLD", (reason,), ledger, until, pct)
    if wants_ev:
        # Site load excludes this new session. Only a later observation with
        # measured EV power and independently verified capacity can justify
        # a simultaneous battery purchase.
        return Advice(
            "EV",
            ("negative_import_ev_first", "await_measured_concurrent_capacity"),
            replace(ledger, imported_kwh=ledger.imported_kwh + added),
            until,
            pct,
            ev_ac_kwh=ev,
            additional_import_kwh=added,
            credit_aud=-added * f.import_rate,
        )
    solar = max(0, net)
    dc_room = 0.95 * limits.capacity - f.battery_kwh
    if pct is not None:
        dc_room = min(
            dc_room, (95 - pct) * limits.capacity / 100 + before.stored - f.battery_kwh
        )
    charge = min(
        _headroom(net, hours, limits),
        limits.charge_kw * hours - solar,
        dc_room / limits.charge_efficiency - solar,
        allowance - added,
    )
    value = None
    reasons = []
    if charge > EPS and f.intervals:
        deadline = (
            f.at_utc.astimezone(LOCAL)
            .replace(hour=16, minute=0, second=0, microsecond=0)
            .astimezone(UTC)
        )
        current = f.battery_kwh + solar * limits.charge_efficiency
        # Any active EV is part of measured site demand on both paths.
        incremental = charge + added
        avoided = before.discharged * limits.wear_per_dc_kwh
        later = _future_value(
            before.stored,
            current + charge * limits.charge_efficiency,
            f,
            deadline,
            limits,
        )
        value = later + avoided - incremental * f.import_rate
        if value + EPS >= incremental * 0.02:
            reasons.append("profitable_negative_import")
        else:
            reasons.append("insufficient_net_value")
            charge = 0.0
    else:
        reasons.append("no_storage_room_or_forecast")
        charge = 0.0
    if not charge:
        return Advice(
            "HOLD", tuple(reasons), ledger, until, pct, net_battery_value_aud=value
        )
    added += charge
    if f.concurrent is not None:
        reasons.append("verified_concurrent_capacity")
    ledger = replace(ledger, imported_kwh=ledger.imported_kwh + added)
    return Advice(
        "BATTERY",
        tuple(reasons),
        ledger,
        until,
        pct,
        battery_ac_kwh=charge,
        additional_import_kwh=added,
        credit_aud=-added * f.import_rate,
        concurrent_recovery=f.concurrent is not None,
        net_battery_value_aud=value,
    )


def _recovery_budget(
    frame: Frame, limits: Limits, deadline: datetime, expected: float
) -> float:
    """Allow extra spend only under a complete, still severe overnight forecast."""
    end = deadline + timedelta(hours=13)
    if (
        limits.exceptional_budget_aud <= 2.50
        or frame.at_utc < deadline - timedelta(hours=3)
        or expected >= 0.85 * limits.capacity - EPS
        or not frame.intervals
        or frame.intervals[-1].start_utc + SLOT < end
    ):
        return limits.budget_aud
    severe = max(limits.floor, limits.capacity * limits.severe_soc_pct / 100)
    for slot in frame.intervals:
        if deadline <= slot.start_utc < end:
            expected = _step(expected, _net(slot, deadline), limits).stored
            if expected <= severe + EPS:
                return limits.exceptional_budget_aud
    return limits.budget_aud


def _warnings(
    f: Frame,
    deadline: datetime,
    limits: Limits,
    ledger: Ledger,
    expected: float,
    hours: float,
    net: float,
    budget: float,
) -> tuple[str, ...]:
    """Optimistic bound. Even house bypass cannot save more than 1/eta per kWh."""
    needed = 0.85 * limits.capacity - expected
    if needed <= EPS:
        return ()
    choices = [(f.import_rate, net, hours)]
    choices.extend(
        (s.import_rate, _net(s, deadline), 1 / 12)
        for s in f.intervals
        if s.start_utc < deadline
    )
    money = max(0, budget - ledger.spent_aud)
    volume = max(0, limits.volume - ledger.imported_kwh)
    for price, surplus, duration in sorted(choices):
        if price > 0.15:
            break
        available = _headroom(surplus, duration, limits)
        if available <= EPS:
            continue
        bypass = min(max(0, -surplus), limits.discharge_kw * duration)
        amount = min(volume, available + bypass)
        if price > 0:
            amount = min(amount, money / price)
            money = max(0, money - amount * price)
        volume -= amount
        needed -= amount / limits.discharge_efficiency
        if needed <= EPS:
            return ()
    return ("85_percent_unreachable",)


def _assess_solar(
    frame: Frame, ledger: Ledger, limits: Limits, stamp: datetime, deadline: datetime
) -> tuple[Ledger, tuple[str, ...], float]:
    """Maintain evidence before pricing this slot. No forecast from a future slot."""
    at = frame.at_utc.astimezone(UTC)
    local = at.astimezone(LOCAL)
    ledger = ledger.for_day(local.date())
    trend = ()
    if 9 <= local.hour < 16:
        forecast = tuple(
            s.solar_p50_kw for s in frame.intervals if s.start_utc < deadline
        )
        if len(forecast) == (deadline - stamp) // SLOT - 1:
            home = frame.household_kw
            if home is None and frame.vehicle is not None and frame.vehicle.idle:
                home = frame.site_kw
            current = Reading(
                stamp,
                frame.solar_kw,
                home,
                forecast,
                frame.intervals[0].demand_kw if forecast else None,
            )
            prior = tuple(
                r for r in ledger.history if stamp - 7 * SLOT <= r.slot_utc < stamp
            )
            trend = deterioration(prior, current)
            ledger = replace(ledger, history=(*prior[-6:], current))
    end = ledger.protect_until_utc
    if end is not None and at >= end:
        end = None
    pair = frame.solar_pair
    if (
        isinstance(pair, SolarPair)
        and pair.healthy is True
        and _aware(pair.observed_at_utc)
        and pair.observed_at_utc.astimezone(LOCAL).date() == local.date()
        and timedelta(0) <= at - pair.observed_at_utc <= 8 * SLOT
        and all(
            _number(kwh) and kwh >= 0 for kwh in (pair.today_kwh, pair.tomorrow_kwh)
        )
    ):
        if max(pair.today_kwh, pair.tomorrow_kwh) < limits.low_solar_kwh:
            end = deadline + timedelta(hours=15)
        elif end is not None and end.astimezone(LOCAL).date() > local.date():
            # A revised same-day forecast can cancel protection. After midnight
            # keep the prior evening's reserve until the morning cutoff.
            end = None
    ledger = replace(ledger, protect_until_utc=end)
    reserve = limits.floor
    if end:
        trend += ("two_low_solar_days",)
        reserve = max(limits.floor, limits.capacity * limits.protected_soc_pct / 100)
    return ledger, trend, reserve


DEFAULT_LIMITS = Limits()


def plan_charging(
    frame: Frame, ledger: Ledger, limits: Limits = DEFAULT_LIMITS
) -> Advice:
    """Estimate one block. The returned ledger assumes acceptance of this block."""
    if not _aware(frame.at_utc):
        return Advice("BLOCKED", ("unknown_time",), ledger)
    at = frame.at_utc.astimezone(UTC)
    stamp = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
    local = at.astimezone(LOCAL)
    deadline = local.replace(hour=16, minute=0, second=0, microsecond=0).astimezone(UTC)
    issue = _issue(frame, ledger, limits, stamp, deadline)
    if issue:
        return Advice("BLOCKED", (issue,), ledger)
    ledger, trend, reserve = _assess_solar(frame, ledger, limits, stamp, deadline)
    result = _plan(frame, ledger, limits, stamp, local, deadline, trend)
    offer = frame.discretionary
    if offer is not None:
        reserve = max(reserve, offer.reserve_kwh)
    later = 0.0
    need = frame.morning_need
    protect_ev = (
        4 <= local.hour < 10 and need is not None and need.expected_ev_ac_kwh >= 3.5
    )
    if protect_ev and need is not None:
        later = min(
            limits.capacity - reserve,
            need.expected_ev_ac_kwh / limits.discharge_efficiency,
        )
        reserve += later
    if offer is not None:
        if not 4 <= local.hour < 7:
            offer = replace(offer, ev_ac_kwh=0.0)
        if local.hour < 5:
            offer = replace(offer, export_ac_kwh=0.0)
        if ledger.protect_until_utc is not None or protect_ev:
            offer = constrain(
                offer,
                available_kwh=frame.battery_kwh,
                protected_kwh=reserve,
                efficiency=limits.discharge_efficiency,
            )
        if result.action != "HOLD" or frame.concurrent is not None:
            # An active charger or a grid purchase rules out another withdrawal.
            offer = replace(offer, ev_ac_kwh=0.0, export_ac_kwh=0.0)
    return replace(
        result,
        solar_risks=trend,
        reserve_kwh=reserve,
        discretionary=offer,
        later_ev_reserve_kwh=later,
    )


def _plan(
    frame: Frame,
    ledger: Ledger,
    limits: Limits,
    stamp: datetime,
    local: datetime,
    deadline: datetime,
    trend: tuple[str, ...],
) -> Advice:
    at = frame.at_utc.astimezone(UTC)
    until = min(stamp + SLOT, frame.quote_end_utc)
    ledger = replace(ledger, last_slot_utc=stamp)
    if not 10 <= local.hour < 16:
        if frame.import_rate < 0:
            return _harvest(frame, replace(ledger, armed=False), limits, until, None)
        return Advice(
            "HOLD", ("outside_recovery",), replace(ledger, armed=False), until
        )
    hours = (until - at).total_seconds() / 3600
    net = (frame.solar_kw - frame.site_kw) * hours
    base = _step(frame.battery_kwh, net, limits, hours)
    expected = base.stored
    for slot in frame.intervals:
        if slot.start_utc >= deadline:
            break
        expected = _step(expected, _net(slot, deadline), limits).stored
    pct = expected * 100 / limits.capacity
    armed = (ledger.armed or pct < 85 - EPS) and pct < 95 - EPS
    ledger = replace(ledger, armed=armed)
    budget = _recovery_budget(frame, limits, deadline, expected)
    warnings = _warnings(frame, deadline, limits, ledger, expected, hours, net, budget)
    if frame.import_rate < 0:
        return replace(_harvest(frame, ledger, limits, until, pct), warnings=warnings)

    def hold(reason: str) -> Advice:
        return Advice("HOLD", (reason,), ledger, until, pct, warnings=warnings)

    if not armed:
        return hold("recovery_not_needed")
    if frame.import_rate > 0.15:
        return hold("price_ceiling")
    allowance = _import_allowance(frame, ledger, limits, hours)
    if frame.import_rate > 0:
        allowance = min(allowance, (budget - ledger.spent_aud) / frame.import_rate)
    bypass = max(0, -net) - base.bought
    solar = max(net, 0)
    target = 0.95 * limits.capacity
    charge = min(
        _headroom(net, hours, limits),
        allowance - bypass,
        (target - frame.battery_kwh) / limits.charge_efficiency - solar,
        (target - expected - base.discharged) / limits.charge_efficiency,
    )
    if charge <= EPS:
        return hold("no_headroom_or_budget")
    extra = charge + bypass
    cost = extra * frame.import_rate
    exceptional = max(0.0, cost - max(0.0, limits.budget_aud - ledger.spent_aud))
    after = frame.battery_kwh + (solar + charge) * limits.charge_efficiency
    value = (
        _future_value(base.stored, after, frame, deadline, limits)
        + base.discharged * limits.wear_per_dc_kwh
        - cost
    )
    # Stress only changes the decision to wait. The trigger, target, budget
    # and late recovery ceiling stay the same for all purchase decisions.
    urgent = bool(trend) and (frame.import_rate <= 0.10 or value >= 0.02 * extra)
    needed = target - expected + 0.8
    cheaper = deep_discount = 0.0
    for s in frame.intervals:
        if s.start_utc >= deadline:
            break
        discount = frame.import_rate - s.import_rate
        if s.import_rate < frame.import_rate - 0.005:
            room = (
                _headroom(_net(s, deadline), 1 / 12, limits) * limits.charge_efficiency
            )
            cheaper += room
            if discount > 0.02 + EPS:
                deep_discount += room
    would_wait = cheaper >= needed
    if would_wait and (not urgent or deep_discount >= needed):
        return hold("sufficient_cheaper_capacity")
    if frame.import_rate <= 0.10:
        reason = "recovery"
    elif local.hour >= 13 and pct < 85 - EPS:
        reason = "late_recovery"
    elif value >= 0.02 * extra:
        reason = "economic_recovery"
    else:
        return replace(hold("insufficient_net_value"), net_battery_value_aud=value)
    ledger = replace(
        ledger,
        spent_aud=ledger.spent_aud + cost,
        imported_kwh=ledger.imported_kwh + extra,
    )
    reasons = (reason,)
    if exceptional > EPS:
        reasons += ("severe_overnight_forecast",)
    if frame.concurrent is not None:
        reasons += ("verified_concurrent_capacity",)
    return Advice(
        "BATTERY",
        reasons,
        ledger,
        until,
        pct,
        net_battery_value_aud=value,
        warnings=warnings,
        brought_forward=would_wait,
        battery_ac_kwh=charge,
        additional_import_kwh=extra,
        cost_aud=cost,
        exceptional_spend_aud=exceptional,
        concurrent_recovery=frame.concurrent is not None,
    )
