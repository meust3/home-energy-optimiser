"""Solar evidence for the read-only charging policy. Power is measured in kW."""

from dataclasses import dataclass
from datetime import datetime, timedelta

STEP = timedelta(minutes=5)


@dataclass(frozen=True)
class SolarPair:
    """Solcast totals for the full local observation date and following day."""

    observed_at_utc: datetime
    today_kwh: float
    tomorrow_kwh: float
    healthy: bool


@dataclass(frozen=True)
class Discretionary:
    """Existing elective offers in AC kWh, household need and reserve in DC kWh."""

    ev_ac_kwh: float
    export_ac_kwh: float
    home_need_kwh: float
    reserve_kwh: float


@dataclass(frozen=True)
class Reading:
    """One measured five-minute sample and the forecast for later slots to 4 pm."""

    slot_utc: datetime
    solar_kw: float
    household_kw: float | None
    forecast_kw: tuple[float, ...]
    next_demand_kw: float | None


def deterioration(previous: tuple[Reading, ...], current: Reading) -> tuple[str, ...]:
    """Compare the same remaining five-minute P50 targets across revisions."""
    new = sum(current.forecast_kw)
    reasons = []
    for r in previous:
        lag = (current.slot_utc - r.slot_utc) // STEP
        if not 1 <= lag <= 6 or len(r.forecast_kw) != len(current.forecast_kw) + lag:
            continue
        old = sum(r.forecast_kw[lag:])
        if old > 0 and new <= old * 0.8 + 1e-9:
            reasons.append("solar_downgrade")
            break
    if len(previous) == 7 and all(
        r.slot_utc == current.slot_utc - (7 - i) * STEP and r.forecast_kw
        for i, r in enumerate(previous)
    ):
        predicted = sum(r.forecast_kw[0] for r in previous[:-1])
        actual = sum(r.solar_kw for r in previous[1:])
        if predicted > 0 and actual < 0.70 * predicted - 1e-9:
            reasons.append("solar_below_70_percent")
        loads = [r.household_kw for r in previous[1:]]
        forecast = [r.next_demand_kw for r in previous[:-1]]
        if None not in loads and None not in forecast:
            used = sum(loads) / 12
            expected = sum(forecast) / 12
            if used + 1e-9 >= max(1.30 * expected, expected + 0.5):
                reasons.append("household_above_forecast")
    return tuple(reasons)


def constrain(
    plan: Discretionary,
    *,
    available_kwh: float,
    protected_kwh: float,
    efficiency: float,
) -> Discretionary:
    """Limit an upstream offer. Never create a new EV or export request."""
    floor = max(protected_kwh, plan.reserve_kwh)
    spare = max(0.0, available_kwh - floor - plan.home_need_kwh)
    ev = min(plan.ev_ac_kwh, spare * efficiency)
    return Discretionary(ev, 0.0, plan.home_need_kwh, floor)
