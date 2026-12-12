"""Replay charging snapshots offline. No hardware or database access.

Run ``python tools/replay_charging.py input.json`` with a bundle such as

    {
      "opening": {"day":"2026-12-12", "spent_aud":0.40, "imported_kwh":5},
      "snapshots": [{
        "at_utc":"2026-12-12T05:55:00Z", "observed_at_utc":"2026-12-12T05:55:00Z",
        "issued_at_utc":"2026-12-12T05:55:00Z", "quote_end_utc":"2026-12-12T06:00:00Z",
        "battery_kwh":5, "solar_kw":0, "site_kw":0, "healthy":true,
        "import_rate":0.10, "export_rate":0.03, "intervals":[]
      }]
    }

The opening ledger is optional. To resume, use the last result's ledger and
start with a later slot. All input rates are in AUD per kWh. The optional
exceptional_budget_aud is the total daily ceiling (2.50 by default, up to
3.50). Supply the same ceiling when resuming an exceptional day.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from math import isfinite
from typing import Any

from energy_optimizer.charging import (
    EPS,
    LOCAL,
    ConcurrentCapacity,
    Frame,
    Interval,
    Ledger,
    Limits,
    MorningNeed,
    Vehicle,
    plan_charging,
    validate_solar_history,
)
from energy_optimizer.solar_guard import Discretionary, Reading, SolarPair
from energy_optimizer.timestamps import aware_datetime, json_safe

_DEFAULT_BUDGET_AUD = Limits().exceptional_budget_aud


def _slot(at: datetime) -> datetime:
    return at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)


def _finite_number(value: object) -> bool:
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _fields(raw: dict, *, forecast: bool = False) -> dict:
    """Decode scalar JSON fields before the dataclasses check required names."""
    if not isinstance(raw, dict):
        raise ValueError("Expected a charging record")
    data = raw.copy()
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ValueError("Non-string field")
        if key.endswith("_utc"):
            if not isinstance(value, str):
                raise ValueError("Expected ISO timestamp")
            data[key] = aware_datetime(value).astimezone(UTC)
        elif key in {
            "healthy",
            "manual",
            "plugged",
            "home",
            "idle",
            "fresh",
            "pending",
            "verified",
        }:
            if type(value) is not bool:
                raise ValueError("Expected boolean")
        elif value is None and (
            key in {"household_kw", "next_demand_kw"}
            or (forecast and key in {"import_rate", "export_rate"})
        ):
            continue
        elif not _finite_number(value):
            raise ValueError("Expected finite number")
    return data


def _frame(snapshot: dict, index: int) -> Frame:
    try:
        if not isinstance(snapshot, dict):
            raise ValueError
        fields = snapshot.copy()
        intervals = fields.pop("intervals")
        if not isinstance(intervals, list):
            raise ValueError
        vehicle = fields.pop("vehicle", None)
        concurrent = fields.pop("concurrent", None)
        morning_need = fields.pop("morning_need", None)
        pair = fields.pop("solar_pair", None)
        offer = fields.pop("discretionary", None)
        return Frame(
            **_fields(fields),
            intervals=tuple(
                Interval(**_fields(point, forecast=True)) for point in intervals
            ),
            vehicle=None if vehicle is None else Vehicle(**_fields(vehicle)),
            concurrent=(
                None
                if concurrent is None
                else ConcurrentCapacity(**_fields(concurrent))
            ),
            morning_need=(
                None if morning_need is None else MorningNeed(**_fields(morning_need))
            ),
            solar_pair=None if pair is None else SolarPair(**_fields(pair)),
            discretionary=None if offer is None else Discretionary(**_fields(offer)),
        )
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ValueError(f"Invalid charging snapshot at index {index}") from None


def _validate_opening(ledger: Ledger, limits: Limits) -> None:
    if not isinstance(ledger, Ledger) or type(ledger.day) is not date:
        raise ValueError("Invalid opening day")
    spent, imported = ledger.spent_aud, ledger.imported_kwh
    # The gross amount can be entered to the nearest cent. Credits do not
    # offset earlier costs, and no accepted purchase may exceed 15 cents/kWh.
    if (
        type(ledger.armed) is not bool
        or type(spent) not in (int, float)
        or type(imported) not in (int, float)
        or not 0 <= spent <= limits.exceptional_budget_aud + EPS
        or not 0 <= imported <= limits.volume + EPS
        or (spent > 0 and imported == 0)
        or spent > imported * 0.15 + 0.005 + EPS
    ):
        raise ValueError("Invalid opening allowance")
    last = ledger.last_slot_utc
    if last is not None and (
        not isinstance(last, datetime)
        or last.utcoffset() is None
        or last.astimezone(LOCAL).date() != ledger.day
        or _slot(last.astimezone(UTC)) != last
    ):
        raise ValueError("Invalid opening slot")
    validate_solar_history(ledger)


def replay_charging(
    snapshots: list[dict],
    *,
    opening: Ledger | None = None,
    exceptional_budget_aud: float = _DEFAULT_BUDGET_AUD,
) -> dict[str, Any]:
    """Replay each recorded frame assuming prior advice was accepted.

    The ledger carries daily totals, recovery state, recent solar readings
    and overnight protection. Each snapshot supplies independent measurements.
    """
    if not isinstance(snapshots, list) or not snapshots:
        raise ValueError("Provide a non-empty list of snapshots")
    limits = Limits(exceptional_budget_aud=exceptional_budget_aud)
    if opening is not None:
        _validate_opening(opening, limits)
    previous = None if opening is None else opening.last_slot_utc
    ledger = opening
    results = []
    for index, snapshot in enumerate(snapshots):
        frame = _frame(snapshot, index)
        at = frame.at_utc
        slot = _slot(at)
        if previous is not None and slot <= previous:
            raise ValueError("Charging slots must be strictly increasing")
        previous = slot
        day = at.astimezone(LOCAL).date()
        if ledger is not None and day < ledger.day:
            raise ValueError("Snapshot predates the opening day")
        ledger = Ledger(day) if ledger is None else ledger.for_day(day)
        advice = plan_charging(frame, ledger, limits)
        if advice.action == "BLOCKED":
            # Consume the slot without spending. Keep overnight protection
            # but break the sequence of verified trend measurements.
            blocked = replace(
                ledger,
                last_slot_utc=slot,
                history=(),
                protect_until_utc=advice.ledger.protect_until_utc
                or ledger.protect_until_utc,
            )
            advice = replace(advice, ledger=blocked)
        ledger = advice.ledger
        row = asdict(advice)
        row["ledger"]["day"] = ledger.day.isoformat()
        results.append(json_safe({"at_utc": at, **row}))
    return {
        "results": results,
        "synthetic_replay": True,
        "database_write_performed": False,
        "snapshot_count": len(results),
        "action_counts": dict(Counter(row["action"] for row in results)),
        "no_command_issued": True,
        "execution_ready": False,
    }


def _reading(raw: dict) -> Reading:
    if not isinstance(raw, dict):
        raise ValueError("Expected a solar reading")
    data = raw.copy()
    forecast = data.pop("forecast_kw")
    if not isinstance(forecast, list) or len(forecast) > 84:
        raise ValueError("Invalid remaining solar forecast")
    return Reading(**_fields(data), forecast_kw=tuple(forecast))


def replay_bundle(bundle: dict) -> dict[str, Any]:
    """Decode the optional opening ledger from a local JSON replay bundle."""
    if (
        not isinstance(bundle, dict)
        or "snapshots" not in bundle
        or set(bundle) - {"snapshots", "opening", "exceptional_budget_aud"}
    ):
        raise ValueError("Expected snapshots with optional opening ledger and budget")
    opening = None
    if "opening" in bundle:
        try:
            raw = bundle["opening"]
            if not isinstance(raw, dict):
                raise ValueError
            data = raw.copy()
            data["day"] = date.fromisoformat(data["day"])
            history = data.pop("history", [])
            if not isinstance(history, list) or len(history) > 7:
                raise ValueError
            data["history"] = tuple(_reading(point) for point in history)
            for key in ("last_slot_utc", "protect_until_utc"):
                if data.get(key) is not None:
                    if not isinstance(data[key], str):
                        raise ValueError
                    data[key] = aware_datetime(data[key]).astimezone(UTC)
            opening = Ledger(**data)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("Invalid opening ledger") from None
    return replay_charging(
        bundle["snapshots"],
        opening=opening,
        exceptional_budget_aud=bundle.get(
            "exceptional_budget_aud", _DEFAULT_BUDGET_AUD
        ),
    )
