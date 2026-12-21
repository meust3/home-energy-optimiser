"""Compact decision records. Never serialize packets, settings or raw telemetry."""

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER = logging.getLogger(__name__)


class _DecisionFile(RotatingFileHandler):
    def handleError(self, record: logging.LogRecord) -> None:
        # The same record still propagates to the App console.
        logging.getLogger("energy_optimizer").warning("EV decision file unavailable")


@contextmanager
def decision_log(path: Path) -> Iterator[None]:
    """Keep the current JSONL file and two backups across App restarts."""
    handler = _DecisionFile(
        path, maxBytes=1_048_576, backupCount=2, encoding="utf-8", delay=True
    )
    previous, disabled = LOGGER.level, LOGGER.disabled
    LOGGER.disabled = False
    LOGGER.setLevel(logging.INFO)
    LOGGER.addHandler(handler)
    try:
        yield
    finally:
        LOGGER.removeHandler(handler)
        LOGGER.setLevel(previous)
        LOGGER.disabled = disabled
        handler.close()


def log_review(kind: str, at: datetime, decision_id: int | None, plan: dict) -> None:
    """Keep diagnostics independent of delivery and session state."""
    try:
        at = at.astimezone(UTC)
        slot = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
        row = {
            "kind": kind,
            "slot_utc": slot.isoformat(),
            "reviewed_utc": at.isoformat(),
            "decision_id": decision_id,
            "calibration_status": plan.get("provenance", {})
            .get("calibration", {})
            .get("status"),
            "ev_only": plan.get("assumptions", {}).get("ev_only"),
            "two_low_solar_days": plan.get("two_low_solar_days", False),
        }
        for key in (
            "policy_version",
            "action",
            "blockers",
            "reasons",
            "next_interval_start_utc",
            "next_ev_ac_kwh",
            "ev_ac_kwh",
            "reserve_kwh",
            "morning_spare_kwh",
        ):
            row[key] = plan.get(key)
        LOGGER.info("%s", json.dumps(row, separators=(",", ":"), allow_nan=False))
    except (AttributeError, ValueError, TypeError, OSError):
        logging.getLogger("energy_optimizer").warning("EV review logging unavailable")
