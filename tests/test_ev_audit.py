"""Local decision audit uses synthetic summaries, without a station."""

import json
from datetime import UTC, datetime

from energy_optimizer.ev_audit import decision_log, log_review

AT = datetime(2026, 12, 15, 20, 30, 20, tzinfo=UTC)


def test_decisions_rotate_and_keep_only_planning_fields(tmp_path):
    path = tmp_path / "ev-decisions.jsonl"
    plan = {
        "action": "CHARGE_EV",
        "blockers": [],
        "next_ev_ac_kwh": 0,
        "ev_ac_kwh": 3.5,
        "observation": {"private": "raw"},
        "assumptions": {"ev_only": True, "private": "raw"},
        "provenance": {"calibration": {"status": "provisional"}, "private": "raw"},
    }
    for index in range(4):
        with path.open("ab") as f:
            f.truncate(1_048_576)
        with decision_log(path):
            log_review("interim", AT, index, plan)
    assert len(list(tmp_path.iterdir())) == 3
    row = json.loads(path.read_text())
    assert "private" not in path.read_text()
    assert row["decision_id"] == 3
    assert row["ev_only"] and row["calibration_status"] == "provisional"
    assert row["next_ev_ac_kwh"] == 0 and row["ev_ac_kwh"] == 3.5


def test_unwritable_log_does_not_change_the_plan(tmp_path):
    plan = {"action": "HOLD", "blockers": ["station_reading_unverified"]}
    with decision_log(tmp_path / "missing" / "decisions.jsonl"):
        log_review("parent", AT, 1, plan)
    assert plan == {"action": "HOLD", "blockers": ["station_reading_unverified"]}
