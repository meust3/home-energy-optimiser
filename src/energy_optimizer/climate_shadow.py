"""Operational household forecast with a paired historical-profile comparator."""

import logging
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite

from energy_optimizer.forecast_calibration import (
    CURRENT_FORECAST_MODEL_VERSION,
    PROFILE_VERSION,
)
from energy_optimizer.models import ForecastRun

LOGGER = logging.getLogger(__name__)

LOCAL = timezone(timedelta(hours=10))
HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Hour:
    start: datetime
    temperature: float
    humidity: float | None


@dataclass(frozen=True)
class Inputs:
    charging: str = "unknown"
    temperature: float | None = None
    humidity: float | None = None
    cooling: bool | None = None
    cooling_evidence: str = "unknown"
    gap: float = 0
    heat: float = 0
    home: bool | None = None
    outlook: tuple[Hour, ...] = ()


def predict(
    issue: datetime, target: datetime, base: float, combined: float, inputs: Inputs
) -> float:
    local = target.astimezone(LOCAL)
    lead = (target - issue) / HOUR
    if (
        not 0 <= lead < 10
        or not 8 <= local.hour < 22
        or inputs.home is False
        or not (inputs.cooling or inputs.home)
    ):
        return combined
    hour = next((p for p in inputs.outlook if p.start <= target < p.start + HOUR), None)
    temp = hour.temperature if hour else inputs.temperature
    humidity = hour.humidity if hour else inputs.humidity
    # A current report is weaker than an hourly forecast as lead grows.
    persistence = 1.0 if hour else max(0, 1 - lead / 7)
    hot = max(0, temp - 26) * persistence if temp is not None else 0
    stored = min(4, inputs.heat / 4) * max(0, 1 - lead / 10)
    pressure = max(hot, stored)
    if not pressure:
        return combined
    routine = {5: 1.0, 6: 0.55}.get(local.weekday(), 0.65)
    watts = pressure * (100 + max(0, (humidity or 0) - 60))
    if inputs.cooling:
        watts += min(1, pressure) * (200 + min(4, inputs.gap) * 50)
    extra = min(1000, watts * routine * (1 if inputs.home else 0.75))
    # Never reverse a recent below-profile observation by jumping to the base.
    return combined + max(0, extra - max(0, combined - base))


@dataclass(frozen=True)
class Context:
    slot: datetime
    received: datetime
    recorded: datetime
    witnessed: datetime
    body: dict
    charging: str = "unknown"


@dataclass(frozen=True)
class Snapshot:
    key: str
    received: datetime
    recorded: datetime
    body: dict


def _outlook(
    issue: datetime, row: Context, snapshot: Snapshot | None
) -> tuple[Hour, ...]:
    if (
        not snapshot
        or snapshot.key != row.body.get("weather_snapshot_id")
        or not snapshot.received <= snapshot.recorded <= issue
    ):
        return ()
    from energy_optimizer.forecast_context import timestamp

    receipt = row.body.get("weather_receipt") or {}
    success = timestamp(receipt.get("cache_success_utc"))
    ttl = min(
        10800, (row.body.get("weather_source") or {}).get("max_age_seconds", 10800)
    )
    if (
        not success
        or success > row.received
        or issue - success > timedelta(seconds=ttl)
    ):
        return ()
    payload = snapshot.body
    issued = payload.get("provider_issue_utc")
    if issued and not (timestamp(issued) and timestamp(issued) <= success):
        return ()
    hours = []
    for point in payload["points"]:
        start = timestamp(point.get("target_utc"))
        if not start or not issue - HOUR < start < issue + 10 * HOUR:
            continue
        t = point["values"].get("temperature", {})
        rh = point["values"].get("humidity", {})
        if (
            t.get("unit") == "°C"
            and t.get("value") is not None
            and -60 <= t["value"] <= 70
        ):
            humidity = rh.get("value") if rh.get("unit") == "%" else None
            hours.append(
                Hour(
                    start,
                    t["value"],
                    humidity if humidity is not None and 0 <= humidity <= 100 else None,
                )
            )
    return tuple(hours)


def _signals(row: Context, at: datetime) -> tuple[dict, list[dict]]:
    from energy_optimizer.forecast_context import timestamp

    outdoor, units = {}, {}
    for item in row.body["readings"]:
        source = item["source"]
        remote = source["scope"] == "remote_weather"
        device = source["entity_id"]
        if not remote and not device.startswith("climate."):
            continue
        report = timestamp(item.get("ha_last_reported") or item.get("ha_last_updated"))
        age = HOUR if remote else HOUR / 4
        if (
            item["availability"] != "valid"
            or not report
            or report > row.received
            or not timedelta() <= at - report <= age
            or item.get("freshness") == "measurement_stale"
        ):
            continue
        fields = outdoor if remote else units.setdefault(device, {})
        fields[source["quantity"]] = item["value"]
    return outdoor, list(units.values())


def prepare(
    issue: datetime, history: list[Context], snapshot: Snapshot | None = None
) -> Inputs:
    rows = {
        r.slot: r
        for r in history
        if issue - 10 * HOUR <= r.slot <= r.received <= r.recorded <= issue
        and r.received <= r.witnessed <= issue
    }
    if not rows or issue - max(rows) > HOUR / 6:
        return Inputs()
    latest = rows[max(rows)]
    weather, units = _signals(latest, issue)
    active = [
        u
        for u in units
        if u.get("activity") == "cooling"
        or (u.get("activity") is None and u.get("mode") == "cool")
    ]
    evidence = "unknown"
    if any(u.get("activity") == "cooling" for u in active):
        evidence = "reported_cooling"
    elif active:
        evidence = "mode_only"
    elif any("mode" in u or "activity" in u for u in units):
        evidence = "inactive"
    gap = max(
        [0.0]
        + [
            u["temperature"] - u["setpoint"]
            for u in active
            if "temperature" in u and "setpoint" in u
        ]
    )
    from energy_optimizer.forecast_context import timestamp

    stamp = timestamp(latest.body.get("presence_reported"))
    home = (
        latest.body.get("tracked_home")
        if stamp and issue - 2 * HOUR <= stamp <= latest.received
        else None
    )
    heat = 0.0
    for slot, row in rows.items():
        local = slot.astimezone(LOCAL)
        if (
            local.date() == issue.astimezone(LOCAL).date()
            and 12 <= local.hour < 18
            and slot + HOUR / 12 <= issue
            and row.received < slot + HOUR / 12
        ):
            temp = _signals(row, row.received)[0].get("temperature")
            if temp is not None:
                heat += max(0, temp - 27) / 12
    return Inputs(
        charging=latest.charging,
        home=home,
        heat=heat,
        temperature=weather.get("temperature"),
        humidity=weather.get("humidity"),
        cooling=bool(active) if evidence != "unknown" else None,
        cooling_evidence=evidence,
        gap=gap,
        outlook=_outlook(issue, latest, snapshot),
    )


def replay(
    issue: datetime,
    points: list[tuple[datetime, float, float]],
    source: str,
    inputs: Inputs,
) -> list[float]:
    """Keep clean offsets and avoid delayed scores during unmetered charging."""
    use_base = inputs.charging == "unmetered" and source != "fresh"
    return [
        predict(issue, at, base, base if use_base else combined, inputs)
        for at, base, combined in points
    ]


MODEL = CURRENT_FORECAST_MODEL_VERSION


def issue_forecast(run: ForecastRun, factory) -> ForecastRun:
    """Build once, retaining unadjusted points for future residuals and scoring."""
    from energy_optimizer import household_shadow as prior

    if (
        factory is None
        or run.metadata.get("training_policy") != "verified_preferred"
        or run.metadata.get("alignment_version") != "full_5m_v1"
        or run.model_version != PROFILE_VERSION
    ):
        return run
    issue = run.created_at_utc
    reason = []
    summary = prior.select_offset(issue, {}, {})
    inputs = Inputs()
    snapshot = None
    try:
        with closing(factory()) as repository:
            try:
                summary = prior.select_offset(
                    issue, *prior.read_inputs(repository, issue, MODEL)
                )
            except Exception as exc:
                LOGGER.warning(
                    "Recent household correction unavailable (%s)", type(exc).__name__
                )
                reason.append("recent_unavailable")
            history, snapshot = _load(repository, issue)
            inputs = prepare(issue, history, snapshot)
    except Exception as exc:
        LOGGER.warning("Climate forecast unavailable (%s)", type(exc).__name__)
        reason.append("context_unavailable")
    points = []
    for p in run.points:
        at = p.period_start_utc
        lead = (at - issue).total_seconds()
        base = p.expected_value
        combined = max(0.0, base + summary["offset_w"] * max(0, 1 - lead / 10800))
        points.append((at, base, combined))
    try:
        values = replay(issue, points, summary["source"], inputs)
        if len(values) != len(points) or not all(
            isfinite(v) and v >= 0 for v in values
        ):
            raise ValueError("invalid household curve")
    except Exception as exc:
        LOGGER.warning("Climate forecast unavailable (%s)", type(exc).__name__)
        values = [b for _, b, _ in points]
        reason.append("profile_fallback")
    decision = dict(
        recent=summary,
        fallback=reason,
        hourly_count=len(inputs.outlook),
        snapshot_id=snapshot.key if snapshot and inputs.outlook else None,
        temperature_c=inputs.temperature,
        humidity_pct=inputs.humidity,
        degree_hours=inputs.heat,
        gap_c=inputs.gap,
        cooling_evidence=inputs.cooling_evidence,
        home=inputs.home,
        charging=inputs.charging,
        changed_slots=sum(v != b for v, (_, b, _) in zip(values, points, strict=True)),
    )
    adjusted = [
        p.model_copy(
            update=dict(
                expected_value=v,
                metadata={**p.metadata, "profile_w": base, "combined_w": combined},
            )
        )
        for p, (_, base, combined), v in zip(run.points, points, values, strict=True)
    ]
    return run.model_copy(
        update=dict(
            model_version=MODEL,
            points=adjusted,
            metadata={
                **run.metadata,
                "climate": decision,
                "profile_model": PROFILE_VERSION,
                "combined_model": prior.MODEL,
            },
        )
    )


def record_profile(repository, run: ForecastRun, run_id: int, clock) -> None:
    from energy_optimizer.arbitrage.capture import CaptureRepository
    from energy_optimizer.household_shadow import KIND

    at = clock()
    if (
        run.model_version != MODEL
        or not run.created_at_utc <= at < run.horizon_start_utc
    ):
        return
    body = dict(
        model=PROFILE_VERSION,
        run_id=run_id,
        issue=run.created_at_utc.isoformat(),
        first=run.horizon_start_utc.isoformat(),
        decision=dict(
            source="profile",
            changed_slots=run.metadata["climate"]["changed_slots"],
            hourly_count=run.metadata["climate"]["hourly_count"],
            recent_source=run.metadata["climate"]["recent"]["source"],
            fallback=run.metadata["climate"]["fallback"],
        ),
        points=[
            [p.period_start_utc.isoformat(), p.expected_value, p.metadata["profile_w"]]
            for p in run.points
        ],
    )
    CaptureRepository(repository).save(
        origin=f"{PROFILE_VERSION}/{run_id}", kind=KIND, at=at, body=body, clock=clock
    )


def _load(repository, issue: datetime) -> tuple[list[Context], Snapshot | None]:
    from sqlalchemy import select

    from energy_optimizer.db.models import ArbitrageCapture as C
    from energy_optimizer.db.models import ArbitrageCommitWitness as W
    from energy_optimizer.db.models import ContextObservation as R
    from energy_optimizer.db.models import Observation as O
    from energy_optimizer.db.models import WeatherContextSnapshot as S

    # One optional, bounded read of previously captured data. No HA or provider calls.
    noon = issue.astimezone(LOCAL).replace(hour=12, minute=0, second=0, microsecond=0)
    lo = max(issue - 10 * HOUR, min(noon, issue - HOUR / 6))
    with repository.transaction() as db:
        results = db.execute(
            select(
                R.slot_utc,
                R.received_at_utc,
                R.recorded_at_utc,
                W.confirmed_at_utc,
                R.body,
                C.origin,
                O.ev_telemetry_fresh,
                O.ev_charging_active,
                O.ev_power_w,
                O.telemetry_is_healthy,
                O.reprocessed_at_utc,
            )
            .select_from(R)
            .join(O, O.slot_utc == R.slot_utc)
            .join(C, C.captured_at_utc == R.received_at_utc)
            .join(W, W.capture_id == C.id)
            .where(
                R.slot_utc.between(lo, issue),
                R.received_at_utc.between(lo, issue),
                R.recorded_at_utc.between(lo, issue),
                O.collected_at_utc <= R.received_at_utc,
                C.kind == "source",
                C.captured_at_utc.between(lo, issue),
                W.confirmed_at_utc <= issue,
            )
            .order_by(R.slot_utc.desc(), R.recorded_at_utc.desc(), R.id)
            .limit(121)
        )
        rows = []
        for (
            slot,
            received,
            recorded,
            witness,
            body,
            origin,
            fresh,
            active,
            ev,
            healthy,
            revised,
        ) in results:
            if origin != slot.isoformat() or not slot <= received <= min(
                recorded, witness
            ):
                continue
            mode = "unknown"
            if healthy and fresh and active is not None and revised is None:
                mode = (
                    ("direct" if ev is not None else "unmetered") if active else "off"
                )
            rows.append(Context(slot, received, recorded, witness, body, mode))
        key = rows[0].body.get("weather_snapshot_id") if rows else None
        snapshot = None
        if key:
            row = db.scalar(
                select(S).where(
                    S.id == key, S.received_at_utc <= issue, S.recorded_at_utc <= issue
                )
            )
            if row:
                snapshot = Snapshot(
                    row.id, row.received_at_utc, row.recorded_at_utc, row.body
                )
    return list(reversed(rows)), snapshot
