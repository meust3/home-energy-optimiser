import importlib.util
import threading
from pathlib import Path


def load_tool():
    path = Path(__file__).parents[1] / "tools" / "run_collector.py"
    spec = importlib.util.spec_from_file_location("run_collector", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_boundary_calculation_avoids_drift():
    module = load_tool()
    assert module.seconds_to_next_boundary(601, 300) == 299


def test_keyboard_interrupt_propagates_for_clean_main_handling():
    module = load_tool()

    def interrupt(_delay):
        raise KeyboardInterrupt

    try:
        module.run(lambda: None, interval=300, sleep=interrupt, clock=lambda: 601)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("KeyboardInterrupt did not propagate")


def test_database_connection_retry_is_bounded():
    module = load_tool()
    attempts = []
    delays = []

    def save():
        attempts.append(1)
        if len(attempts) < 3:
            raise module.DatabaseConnectionError("temporary")
        return "saved"

    assert module.save_with_retry(save, sleep=delays.append) == "saved"
    assert len(attempts) == 3
    assert delays == [1, 2]


def test_stop_event_prevents_future_collection_attempts():
    module = load_tool()
    stop = threading.Event()
    stop.set()
    calls = []
    module.run(lambda: calls.append(1), interval=300, stop_event=stop)
    assert calls == []


def test_disconnection_lookup_only_after_insert_and_original_headroom(
    monkeypatch, config, healthy_states
):
    from unittest.mock import MagicMock

    from energy_optimizer import ev_chart

    module = load_tool()
    prefix = "sensor.ev_charger_test"
    config.ev_chart_charger_prefix = prefix
    events = []
    store = MagicMock()
    outcomes = iter(module.DuplicateResult)

    def save(observation):
        events.append("save")
        return next(outcomes)

    store.save.side_effect = save
    client = MagicMock()
    client.get_states.return_value = healthy_states
    client.__enter__.return_value = client
    monkeypatch.setattr(module, "load_config", lambda: config)
    monkeypatch.setattr(module, "load_database_url", lambda: "unused")
    monkeypatch.setattr(module, "ObservationStore", lambda: store)
    monkeypatch.setattr(module, "HomeAssistantClient", lambda *a, **kw: client)
    monkeypatch.setattr(module, "configure_logging", lambda: None)
    monkeypatch.setattr(ev_chart, "capture_charger", lambda *a: events.append("chart"))
    monkeypatch.setattr(ev_chart, "capture_station_history", lambda *a: None)
    monkeypatch.setattr(
        module, "capture_disconnection", lambda *a: events.append("score")
    )

    def run(collect_once, **kwargs):
        for _ in module.DuplicateResult:
            collect_once()

    monkeypatch.setattr(module, "run", run)
    assert (
        module.main(
            score_snapshot=lambda prefix: [],
            on_headroom_power=lambda slot, power: events.append("headroom"),
        )
        == 0
    )
    original = ["save", "headroom", "chart"]
    assert events == [*original, "score", *original, *original]
    store.close.assert_called_once()
