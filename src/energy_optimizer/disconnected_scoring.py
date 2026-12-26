"""Optional, contemporaneous station evidence for household scoring only."""

import asyncio
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from energy_optimizer.arbitrage.capture import (
    VERSION,
    CaptureRepository,
    decode_capture_body,
)
from energy_optimizer.arbitrage.decision_types import digest
from energy_optimizer.db.models import (
    ArbitrageCapture,
    ArbitrageCommitWitness,
    EVSessionAnnotationRow,
)
from energy_optimizer.models import (
    CollectorConfig,
    EnergyObservation,
    HomeAssistantState,
)
from energy_optimizer.parsing import parse_bool
from energy_optimizer.timestamps import aware_datetime

SOURCE = "station_disconnected_v1"
UNKNOWN = "configured_ev_status_unknown_without_ac_power"
WINDOW = timedelta(minutes=5)
MAX_AGE = timedelta(seconds=120)
LOGGER = logging.getLogger(__name__)
Snapshot = Callable[[str], list[dict]]


def station_reports(prefix: str, token: str) -> list[dict]:
    """One time-limited Core cache read, independent of the EV guard session."""
    from energy_optimizer.ev_ha_socket import CoreSocket

    async def read() -> list[dict]:
        async with asyncio.timeout(2), CoreSocket(token) as socket:
            return await socket.station_snapshot(prefix)

    return asyncio.run(read())


def _idle(field: str, value: str, unit: str | None) -> bool:
    if not isinstance(value, str):
        return False
    if field == "charging_power":
        # Exact meter zero only. Do not round a small positive value down.
        return unit in ("W", "kW") and re.fullmatch(r"0+(?:\.0+)?", value) is not None
    return (
        value.lower()
        == {"plug": "disconnected", "status": "available", "switch": "off"}[field]
    )


def _station_states(
    states: Mapping[str, HomeAssistantState], prefix: str, observed: datetime
) -> dict:
    changes = {}
    for field in ("plug", "status", "charging_power"):
        key = f"{prefix}_{field}"
        state = states.get(key)
        if (
            state is None
            or state.entity_id != key
            or not _idle(
                field, state.state, state.attributes.get("unit_of_measurement")
            )
            or not state.last_changed <= state.last_updated <= observed
            or state.last_changed > observed - WINDOW
        ):
            return {}
        changes[field] = state.last_changed.isoformat()
    return changes


def _confirmed(
    body: dict, observed: datetime, received: datetime, watts: float
) -> bool:
    if (
        aware_datetime(body["observed"]) != observed
        or body["house_w"] != watts
        or not timedelta(0) <= received - observed <= MAX_AGE
    ):
        return False
    for field in ("plug", "status", "charging_power", "switch"):
        report = body["reports"].get(field)
        if not report or not report.get("reported"):
            return False
        stamp = aware_datetime(report["reported"])
        if not received - MAX_AGE <= stamp <= observed or not _idle(
            field, report["value"], report["unit"]
        ):
            return False
        if (
            field != "switch"
            and aware_datetime(body["changed"][field]) > observed - WINDOW
        ):
            return False
    return True


def capture_disconnection(
    observation: EnergyObservation,
    states: Mapping[str, HomeAssistantState],
    config: CollectorConfig,
    snapshot: Snapshot,
    repository_factory: Callable,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> bool:
    """Run only after core insert. Never update the observation or EV flags."""
    try:
        prefix = config.ev_chart_charger_prefix
        observed = observation.observed_at_utc
        slot = observation.slot_utc
        watts = observation.house_consumption_w
        if (
            not prefix
            or not config.ev_vehicle_enabled
            or observation.baseline_exclusion_reason != UNKNOWN
            or not observation.data_health.telemetry.is_healthy
            or observation.ev_vehicle.telemetry_fresh is not False
            or observation.ev_source != "byd_vehicle_cloud"
            or watts is None
            or not math.isfinite(watts)
            or watts < 0
            or not slot <= observed < slot + WINDOW
        ):
            return False
        for entity in (
            config.ev_vehicle_charging_entity_id,
            config.ev_vehicle_plugged_entity_id,
            config.ev_charging_active_entity_id,
            config.ev_plugged_in_entity_id,
        ):
            if entity and entity in states and parse_bool(states[entity].state) is True:
                return False
        changes = _station_states(states, prefix, observed)
        if not changes:
            return False
        keys = {f"{prefix}_{field}": field for field in changes}
        keys[f"switch.{prefix.removeprefix('sensor.')}_start_charging"] = "switch"
        reports = {}
        for row in snapshot(prefix):
            field = keys.get(row["entity_id"])
            if field is None:
                continue
            if field in reports:
                return False
            if field != "switch" and (
                not row.get("last_reported")
                or aware_datetime(row["last_reported"])
                < states[row["entity_id"]].last_updated
            ):
                return False
            reports[field] = {
                "value": row["state"],
                "unit": row["attributes"].get("unit_of_measurement"),
                "reported": row["last_reported"],
            }
        received = clock()
        body = {
            "observed": observed.isoformat(),
            "house_w": watts,
            "changed": changes,
            "reports": reports,
        }
        if received >= slot + WINDOW or not _confirmed(body, observed, received, watts):
            return False
        with closing(repository_factory()) as repository:
            CaptureRepository(repository).save(
                origin=slot.astimezone(UTC).isoformat(),
                kind=SOURCE,
                at=received,
                body=body,
                clock=clock,
            )
        return True
    except Exception as exc:
        LOGGER.warning(
            "Optional disconnected score evidence unavailable (%s)", type(exc).__name__
        )
        return False


def confirmed_slots(
    session: Session, rows: Sequence[Mapping[str, Any]]
) -> set[datetime]:
    """Read at most one immutable, witnessed proof per candidate observation."""
    candidates = {}
    for row in rows:
        watts = row["house_consumption_w"]
        if (
            row["baseline_exclusion_reason"] == UNKNOWN
            and row["telemetry_is_healthy"]
            and not row["baseline_training_eligible"]
            and row["ev_source"] == "byd_vehicle_cloud"
            and row["ev_telemetry_fresh"] is False
            and row["ev_charging_active"] is None
            and row["ev_plugged_in"] is None
            and row["ev_power_w"] is None
            and row["ev_session_id"] is None
            and watts is not None
            and math.isfinite(watts)
            and watts >= 0
            and watts == row["baseline_house_consumption_w"]
        ):
            origin = row["slot_utc"].astimezone(UTC).isoformat()
            key = digest({"origin": origin, "kind": SOURCE, "version": VERSION})
            candidates[key] = row
    if not candidates:
        return set()
    statement = (
        select(ArbitrageCapture, ArbitrageCommitWitness.confirmed_at_utc)
        .join(
            ArbitrageCommitWitness,
            ArbitrageCommitWitness.capture_id == ArbitrageCapture.id,
        )
        .where(ArbitrageCapture.id.in_(candidates), ArbitrageCapture.kind == SOURCE)
    )
    accepted = set()
    for capture, witness in session.execute(statement):
        row = candidates[capture.id]
        slot = row["slot_utc"]
        observed = row["collected_at_utc"]
        try:
            body = decode_capture_body(capture.body)
            if (
                capture.origin == slot.astimezone(UTC).isoformat()
                and slot
                <= observed
                <= capture.captured_at_utc
                <= witness
                < slot + WINDOW
                and digest(body) == capture.body_sha256
                and _confirmed(
                    body, observed, capture.captured_at_utc, row["house_consumption_w"]
                )
            ):
                accepted.add(slot)
        except (KeyError, ValueError, TypeError, OverflowError, AttributeError):
            continue
    if accepted:
        accepted.difference_update(
            session.scalars(
                select(EVSessionAnnotationRow.slot_utc).where(
                    EVSessionAnnotationRow.slot_utc.in_(accepted)
                )
            )
        )
    return accepted
