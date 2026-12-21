import importlib.util
import json
import logging
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import energy_optimizer.home_assistant_app as app_module
from energy_optimizer.config import ConfigurationError, load_config
from energy_optimizer.db.engine import DatabaseConnectionError
from energy_optimizer.db.redaction import redact_database_urls
from energy_optimizer.home_assistant import HomeAssistantClient
from energy_optimizer.home_assistant_app import (
    APP_VERSION,
    SUPERVISOR_CORE_API_URL,
    AppHealth,
    HomeAssistantAppOptions,
    app_environment,
    load_app_options,
    postgresql_url,
    redact_runtime_error,
    validate_startup,
)


def _options(**updates):
    values = {
        "db_host": "db.example.invalid",
        "db_port": 55432,
        "db_name": "home_energy",
        "db_user": "test_user",
        "db_password": "test-password@:/",
    }
    values.update(updates)
    return HomeAssistantAppOptions.model_validate(values)


def _load_app_tool():
    tools_path = Path(__file__).parents[1] / "tools"
    sys.path.insert(0, str(tools_path))
    try:
        spec = importlib.util.spec_from_file_location(
            "run_home_assistant_app_security_test",
            tools_path / "run_home_assistant_app.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(tools_path))


def test_app_configuration_parsing(tmp_path):
    path = tmp_path / "options.json"
    path.write_text(json.dumps(_options().model_dump(mode="json")), encoding="utf-8")
    loaded = load_app_options(path)
    assert loaded.db_host == "db.example.invalid"
    assert loaded.db_port == 55432


def test_app_sign_options_accept_valid_installation_settings():
    options = _options(
        grid_power_sign="positive_export",
        battery_power_sign="positive_discharge",
        sign_convention_confidence="high",
        sign_convention_supporting_samples=175,
        balance_tolerance_w=250,
    )
    assert options.grid_power_sign == "positive_export"
    assert options.battery_power_sign == "positive_discharge"
    assert options.sign_convention_confidence == "high"
    assert options.sign_convention_supporting_samples == 175
    assert options.balance_tolerance_w == 250


def test_app_sign_options_keep_safe_generic_defaults():
    options = _options()
    assert options.grid_power_sign == "unknown"
    assert options.battery_power_sign == "unknown"
    assert options.sign_convention_confidence == "unconfirmed"
    assert options.sign_convention_supporting_samples == 0
    assert options.balance_tolerance_w == 250


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("grid_power_sign", "positive_charge"),
        ("battery_power_sign", "positive_import"),
        ("sign_convention_confidence", "certain"),
        ("sign_convention_supporting_samples", -1),
        ("balance_tolerance_w", 0),
    ],
)
def test_app_sign_options_reject_invalid_values(field, value):
    with pytest.raises(ValueError):
        _options(**{field: value})


@pytest.mark.parametrize(
    "updates",
    [
        {"grid_power_sign": "positive_export"},
        {
            "grid_power_sign": "positive_export",
            "battery_power_sign": "positive_discharge",
        },
        {"sign_convention_confidence": "high"},
        {"sign_convention_supporting_samples": 1},
    ],
)
def test_app_sign_options_reject_inconsistent_confirmation(updates):
    with pytest.raises(ValueError):
        _options(**updates)


def test_missing_database_password_rejects_startup(tmp_path):
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"db_host": "nas.local"}), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="schema validation"):
        load_app_options(path)


def test_empty_database_password_rejects_startup(tmp_path):
    path = tmp_path / "options.json"
    path.write_text(
        json.dumps({"db_host": "nas.local", "db_password": ""}), encoding="utf-8"
    )
    with pytest.raises(ConfigurationError, match="non-empty database password"):
        load_app_options(path)


def test_options_permission_denied_has_secret_safe_diagnostic(monkeypatch, tmp_path):
    path = tmp_path / "options.json"
    password = "permission-test-password"

    def deny_read(_self, **_kwargs):
        raise PermissionError("denied while reading " + password)

    monkeypatch.setattr(Path, "read_text", deny_read)
    with pytest.raises(ConfigurationError, match="permission denied") as raised:
        load_app_options(path)
    assert password not in str(raised.value)


def test_missing_options_file_has_specific_diagnostic(tmp_path):
    with pytest.raises(ConfigurationError, match="file not found"):
        load_app_options(tmp_path / "missing.json")


def test_malformed_options_json_has_specific_secret_safe_diagnostic(tmp_path):
    path = tmp_path / "options.json"
    secret_fragment = "malformed-secret"
    path.write_text('{"db_password":"' + secret_fragment, encoding="utf-8")
    with pytest.raises(ConfigurationError, match="malformed JSON") as raised:
        load_app_options(path)
    assert secret_fragment not in str(raised.value)


def test_options_path_environment_override(monkeypatch, tmp_path):
    path = tmp_path / "overridden-options.json"
    path.write_text(json.dumps(_options().model_dump(mode="json")), encoding="utf-8")
    monkeypatch.setenv("HOME_ENERGY_APP_OPTIONS_PATH", str(path))
    loaded = load_app_options()
    assert loaded.db_host == "db.example.invalid"
    assert path.exists()


def test_ephemeral_options_copy_is_deleted_after_parsing(monkeypatch, tmp_path):
    path = tmp_path / "runtime" / "options.json"
    path.parent.mkdir()
    path.write_text(json.dumps(_options().model_dump(mode="json")), encoding="utf-8")
    monkeypatch.setattr(app_module, "EPHEMERAL_OPTIONS_PATH", path)
    monkeypatch.setenv("HOME_ENERGY_APP_OPTIONS_PATH", str(path))
    loaded = load_app_options()
    assert loaded.db_user == "test_user"
    assert not path.exists()


def test_supervisor_options_file_is_never_deleted(monkeypatch, tmp_path):
    path = tmp_path / "data" / "options.json"
    path.parent.mkdir()
    path.write_text(json.dumps(_options().model_dump(mode="json")), encoding="utf-8")
    monkeypatch.setattr(app_module, "SUPERVISOR_OPTIONS_PATH", path)
    monkeypatch.delenv("HOME_ENERGY_APP_OPTIONS_PATH", raising=False)
    load_app_options()
    assert path.exists()


def test_invalid_database_port_rejects_startup():
    with pytest.raises(ValueError):
        _options(db_port=70000)


def test_forecast_options_default_disabled_and_validate_bounds():
    options = _options()
    assert options.forecast_operations_enabled is False
    assert options.forecast_interval_minutes == 30
    assert options.forecast_horizon_hours == 24
    assert options.reserve_snapshot_enabled is True
    with pytest.raises(ValueError):
        _options(forecast_max_runtime_seconds=10)
    with pytest.raises(ValueError):
        _options(forecast_interval_minutes=30, forecast_alignment_minutes=20)


def test_shadow_options_default_to_disabled_hold_only_and_conservative_limits():
    options = _options()
    assert options.shadow_decisioning_enabled is False
    assert options.shadow_allow_non_hold_recommendations is False
    assert options.shadow_decision_interval_minutes == 30
    assert options.shadow_decision_max_runtime_seconds == 60
    assert options.shadow_min_expected_value_aud == pytest.approx(0.25)
    assert options.shadow_outcome_scoring_delay_minutes == 10
    assert options.shadow_max_export_power_w == 0
    assert options.shadow_max_discharge_power_w == 0
    assert options.shadow_import_limit_w == 0


def test_enabled_shadow_interval_must_share_forecast_coordinator_boundary():
    with pytest.raises(ValueError, match="must match the forecast interval"):
        _options(
            forecast_operations_enabled=True,
            forecast_interval_minutes=30,
            shadow_decisioning_enabled=True,
            shadow_decision_interval_minutes=15,
        )


def test_enabled_shadow_requires_forecast_and_reserve_sequence():
    with pytest.raises(ValueError, match="requires forecast operations"):
        _options(shadow_decisioning_enabled=True)
    with pytest.raises(ValueError, match="requires reserve snapshots"):
        _options(
            forecast_operations_enabled=True,
            reserve_snapshot_enabled=False,
            shadow_decisioning_enabled=True,
        )


def test_existing_v050_options_receive_safe_v051_runtime_defaults(tmp_path):
    """Supervisor may preserve old JSON; missing fields still fail safe in App code."""
    path = tmp_path / "v050-options.json"
    path.write_text(
        json.dumps(
            {
                "db_host": "db.example.invalid",
                "db_port": 55432,
                "db_name": "home_energy",
                "db_user": "test_user",
                "db_password": "test-password",
                "forecast_operations_enabled": True,
            }
        ),
        encoding="utf-8",
    )
    options = load_app_options(path)
    assert options.demand_training_policy == "verified_preferred"
    assert options.retention_enabled is False
    environment = app_environment(options, supervisor_token="example-token")
    assert environment["DEMAND_TRAINING_POLICY"] == "verified_preferred"
    assert environment["RETENTION_ENABLED"] == "false"


def test_postgresql_url_encodes_credentials():
    url = postgresql_url(_options())
    assert "test_user:test-password%40%3A%2F@db.example.invalid:55432" in url


def test_app_environment_uses_supervisor_proxy_and_never_sqlite():
    environment = app_environment(
        _options(
            grid_power_sign="positive_export",
            battery_power_sign="positive_discharge",
            sign_convention_confidence="high",
            sign_convention_supporting_samples=175,
            balance_tolerance_w=250,
        ),
        supervisor_token="example-token",
    )
    assert environment["HA_URL"] == SUPERVISOR_CORE_API_URL
    assert environment["HA_TOKEN"] == "example-token"
    assert environment["DATABASE_URL"].startswith("postgresql+psycopg://")
    assert "sqlite" not in environment["DATABASE_URL"]
    assert environment["GRID_POWER_SIGN"] == "positive_export"
    assert environment["BATTERY_POWER_SIGN"] == "positive_discharge"
    assert environment["SIGN_CONVENTION_CONFIDENCE"] == "high"
    assert environment["SIGN_CONVENTION_SUPPORTING_SAMPLES"] == "175"
    assert environment["BALANCE_TOLERANCE_W"] == "250.0"
    assert environment["FORECAST_OPERATIONS_ENABLED"] == "false"
    assert environment["FORECAST_INTERVAL_MINUTES"] == "30"
    assert environment["FORECAST_HORIZON_HOURS"] == "24"
    assert environment["FORECAST_ALIGNMENT_MINUTES"] == "30"
    assert environment["FORECAST_SCORING_DELAY_MINUTES"] == "10"
    assert environment["FORECAST_MAX_RUNTIME_SECONDS"] == "120"
    assert environment["DEMAND_TRAINING_POLICY"] == "verified_preferred"
    assert environment["FORECAST_POINT_RETENTION_DAYS"] == "90"
    assert environment["FORECAST_RUN_RETENTION_DAYS"] == "365"
    assert environment["RETENTION_ENABLED"] == "false"
    assert environment["CALIBRATION_WINDOW_DAYS"] == "30"
    assert environment["CALIBRATION_MIN_COMPLETE_DAYS"] == "7"
    assert environment["CALIBRATION_COMPLETE_DAY_COVERAGE_PERCENT"] == "95.0"
    assert environment["CALIBRATION_MIN_WEEKDAY_DAYS"] == "5"
    assert environment["CALIBRATION_MIN_WEEKEND_DAYS"] == "1"
    assert environment["RESERVE_SNAPSHOT_ENABLED"] == "true"


def test_app_requires_supervisor_token(monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    with pytest.raises(ConfigurationError, match="SUPERVISOR_TOKEN"):
        app_environment(_options())


def test_supervisor_proxy_url_does_not_duplicate_api_path():
    session = SimpleNamespace(headers={}, calls=[])

    def get(url, timeout):
        session.calls.append((url, timeout))
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: [],
        )

    session.get = get
    client = HomeAssistantClient(SUPERVISOR_CORE_API_URL, "token", session=session)
    client.get_states([])
    assert session.calls[0][0] == "http://supervisor/core/api/states"


def test_app_startup_rejects_sqlite_before_connecting():
    with pytest.raises(ConfigurationError, match="SQLite fallback is disabled"):
        validate_startup(
            database_url="sqlite:///data/energy_history.db",
            ha_url=SUPERVISOR_CORE_API_URL,
            ha_token="token",
            repository_factory=lambda _url: pytest.fail("must not connect"),
        )


def test_postgresql_connection_failure_rejects_startup():
    def fail(_url):
        raise DatabaseConnectionError("unreachable")

    with pytest.raises(DatabaseConnectionError, match="unreachable"):
        validate_startup(
            database_url="postgresql+psycopg://user:secret@nas/db",
            ha_url=SUPERVISOR_CORE_API_URL,
            ha_token="token",
            repository_factory=fail,
        )


def test_wrong_alembic_revision_rejects_startup(monkeypatch):
    repository = SimpleNamespace(
        engine=object(),
        ping=lambda: True,
        close=lambda: None,
    )
    monkeypatch.setattr(
        "energy_optimizer.home_assistant_app.current_revision", lambda _engine: "old"
    )
    monkeypatch.setattr(
        "energy_optimizer.home_assistant_app.expected_revision",
        lambda: "20260810_01",
    )
    with pytest.raises(ConfigurationError, match="20260810_01 expected; found old"):
        validate_startup(
            database_url="postgresql+psycopg://user:secret@nas/db",
            ha_url=SUPERVISOR_CORE_API_URL,
            ha_token="token",
            repository_factory=lambda _url: repository,
        )


def test_startup_home_assistant_check_is_get_only(monkeypatch):
    class Repository:
        engine = object()

        def ping(self):
            return True

        def table_counts(self):
            return SimpleNamespace(
                observations=1,
                forecast_runs=0,
                forecast_points=0,
                observation_derivations=0,
                ev_session_annotations=0,
                ev_session_annotation_rows=0,
                forecast_point_scores=0,
                forecast_operation_attempts=0,
                reserve_runs=0,
                reserve_opportunity_evaluations=0,
                forecast_accuracy_rollups=0,
                forecast_maintenance_runs=0,
                shadow_decision_runs=0,
                shadow_decision_candidates=0,
                shadow_decision_outcomes=0,
            )

        def close(self):
            return None

    class Client:
        def __init__(self, *_args, **_kwargs):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def check_api(self):
            self.calls.append("GET /api/")
            return {}

        def get_states(self, ids):
            self.calls.append("GET /api/states")
            return dict.fromkeys(ids, object())

    monkeypatch.setattr(
        "energy_optimizer.home_assistant_app.current_revision",
        lambda _engine: "20260810_01",
    )
    monkeypatch.setattr(
        "energy_optimizer.home_assistant_app.expected_revision",
        lambda: "20260810_01",
    )
    validate_startup(
        database_url="postgresql+psycopg://user:secret@nas/db",
        ha_url=SUPERVISOR_CORE_API_URL,
        ha_token="token",
        repository_factory=lambda _url: Repository(),
        client_factory=Client,
    )
    assert not hasattr(Client, "post")


def test_database_url_and_supervisor_token_are_not_logged(caplog):
    secret_url = (
        "postgresql+psycopg://test_user:test-password@db.example.invalid/test_db"
    )
    token = "example-supervisor-token"
    with caplog.at_level(logging.INFO):
        logging.getLogger("test").info("%s %s", redact_database_urls(secret_url), "ok")
    assert "test-password" not in caplog.text
    assert token not in caplog.text


def test_runtime_error_redacts_database_password_token_and_authorization_header():
    password = "example-database-password"
    token = "example-supervisor-token"
    error = (
        "authentication failed for postgresql+psycopg://test_user:"
        f"{password}@db.example.invalid/test_db; Authorization: Bearer {token}"
    )
    redacted = redact_runtime_error(error, password, token)
    assert password not in redacted
    assert token not in redacted
    assert "***" in redacted


@pytest.mark.parametrize("failure_kind", ["startup", "database_authentication"])
def test_app_failure_logs_never_contain_runtime_secrets(
    monkeypatch, caplog, failure_kind
):
    module = _load_app_tool()
    options = _options(db_password="example-database-password")
    token = "example-supervisor-token"
    monkeypatch.setenv("SUPERVISOR_TOKEN", token)
    monkeypatch.setattr(module, "load_app_options", lambda: options)

    def fail(_options):
        raise DatabaseConnectionError(
            f"{failure_kind}: postgresql+psycopg://test_user:"
            "example-database-password@db.example.invalid/test_db "
            f"Authorization: Bearer {token}"
        )

    monkeypatch.setattr(module, "_run", fail)
    with caplog.at_level(logging.ERROR):
        assert module.main() == 1
    assert "example-database-password" not in caplog.text
    assert token not in caplog.text
    assert "Authorization: Bearer [REDACTED]" in caplog.text


def test_invalid_options_error_never_dumps_options_json(tmp_path):
    password = "example-database-password"
    path = tmp_path / "options.json"
    path.write_text(
        json.dumps({"db_host": "", "db_password": password}), encoding="utf-8"
    )
    with pytest.raises(ConfigurationError) as raised:
        load_app_options(path)
    assert password not in str(raised.value)
    assert "db_password" not in str(raised.value)


def _guard_options(**changes):
    return _options(
        **(
            dict(
                ev_guard_enabled=True,
                ev_guard_notify_service="mobile_app_fixture",
                ev_chart_charger_prefix="sensor.ev_charger_fixture",
                ev_guard_charger_switch="switch.ev_charger_fixture_start_charging",
                ev_vehicle_enabled=True,
                forecast_operations_enabled=True,
                shadow_decisioning_enabled=True,
                shadow_max_discharge_power_w=9999,
                grid_power_sign="positive_export",
                battery_power_sign="positive_discharge",
                sign_convention_confidence="high",
                sign_convention_supporting_samples=175,
                solar_headroom_enabled=True,
                solar_headroom_charger_kw=7,
                ev_target_percent=100,
                ev_usable_kwh=60,
                ev_weekday_departure="07:00",
                ev_weekend_departure="07:00",
            )
            | changes
        )
    )


def test_ev_guard_defaults_to_off_with_no_charger_or_phone_bound():
    options = _options()
    assert options.ev_guard_enabled is False
    assert options.ev_guard_notify_service == options.ev_guard_charger_switch == ""
    assert _guard_options().ev_guard_enabled is True
    assert _guard_options(solar_headroom_charger_kw=6.6).ev_guard_enabled is True


@pytest.mark.parametrize(
    "updates",
    [
        {"ev_guard_notify_service": ""},
        {"ev_guard_notify_service": "notify.mobile_app_fixture"},
        {"ev_guard_notify_service": "mobile_app_"},
        {"ev_guard_notify_service": "mobile_app_fixture/service"},
        {"ev_guard_charger_switch": ""},
        {"ev_guard_charger_switch": "switch.ev_charger_other_start_charging"},
        {"ev_guard_charger_switch": "switch.ev_charger_fixture_plug_and_charge"},
        {"ev_chart_charger_prefix": ""},
        {"ev_vehicle_enabled": False},
        {"solar_headroom_enabled": False},
        {"solar_headroom_ev_only": False},
        {"solar_headroom_charger_kw": 0},
        {"solar_headroom_charger_kw": 7.01},
        {"ev_target_percent": 80},
        {"ev_weekday_departure": ""},
        {"ev_weekend_departure": "07:01"},
        {"timezone": "UTC"},
        {"shadow_allow_non_hold_recommendations": True},
        {"shadow_max_discharge_power_w": 0},
        {"shadow_max_discharge_power_w": 10000},
        dict(
            grid_power_sign="unknown",
            battery_power_sign="unknown",
            sign_convention_confidence="unconfirmed",
            sign_convention_supporting_samples=0,
        ),
    ],
)
def test_ev_guard_requires_matching_identity_alerts_and_bounded_policy(updates):
    with pytest.raises(ValueError):
        _guard_options(**updates)


def test_guard_receives_only_new_review_copies_outside_health_lock():
    health = AppHealth(900)
    now = datetime(2026, 12, 11, 19, tzinfo=UTC)
    seen = []

    def consume(plan):
        assert health._lock.acquire(blocking=False)
        health._lock.release()
        seen.append(plan["action"])
        plan["assumptions"].clear()

    health.set_headroom_consumer(consume)
    health.record_headroom_review(
        42, now, {"action": "CHARGE_EV", "assumptions": {"ev_only": True}}
    )
    assert health.latest_headroom_review(42, now=now)["assumptions"] == {
        "ev_only": True
    }
    health.record_headroom_review(
        42, now + timedelta(minutes=5), {"action": "HOLD", "assumptions": {}}
    )
    health.set_headroom_consumer(None)
    health.record_headroom_review(43, now + timedelta(minutes=30), {"action": "HOLD"})
    assert seen == ["CHARGE_EV", "HOLD"]


@pytest.mark.parametrize("enabled", [False, True])
def test_guard_host_only_runs_when_enabled_and_shuts_down_on_failure(
    monkeypatch, enabled
):
    app = _load_app_tool()
    options = _guard_options() if enabled else _options()
    events = []
    current = datetime(2026, 12, 11, 19, tzinfo=UTC)
    token = object()

    def recheck(now, evidence):
        return {}

    class Host:
        def __init__(self, **params):
            assert params == dict(
                options=options,
                token=token,
                checkpoint=Path("/data/ev-session/state.json"),
                confirmed_review=recheck,
            )
            events.append("init")

        def start(self):
            events.append("start")

        def review(self, plan):
            events.append(plan["action"])

        def charger_reading(self, now):
            events.append("sample")
            return dict(slot_utc=current, last_reported=now, power=6600, unit="W")

        def stop(self):
            events.append("stop")

    monkeypatch.setitem(
        sys.modules, "energy_optimizer.ev_ha_runtime", SimpleNamespace(EVGuardHost=Host)
    )
    monkeypatch.setattr(app, "os", SimpleNamespace(environ={}))
    monkeypatch.setattr(app, "app_ai_environment", lambda: {})
    monkeypatch.setattr(
        app,
        "app_environment",
        lambda _: {"DATABASE_URL": postgresql_url(options), "HA_TOKEN": token},
    )
    monkeypatch.setattr(
        app,
        "load_config",
        lambda **_: SimpleNamespace(
            ha_url="", ha_token=token, request_timeout_seconds=5
        ),
    )
    monkeypatch.setattr(app, "validate_startup", lambda **_: None)
    monkeypatch.setattr(app, "build_weather_collector", lambda *a, **kw: None)
    monkeypatch.setattr(
        app, "signal", SimpleNamespace(signal=lambda *a: None, SIGTERM=1, SIGINT=2)
    )
    worker = SimpleNamespace(
        join=lambda **_: None, shutdown=lambda: None, server_close=lambda: None
    )
    monkeypatch.setattr(
        app, "start_dashboard_server", lambda *a, **kw: (worker, worker)
    )
    monkeypatch.setattr(
        app,
        "threading",
        SimpleNamespace(
            Event=app.threading.Event,
            Thread=lambda target, **_: SimpleNamespace(start=target, join=worker.join),
        ),
    )
    health_objects = []

    def coordinator(*, health, **kw):
        health_objects.append(health)

        def run():
            old = current - timedelta(hours=1)
            health.record_headroom_power(current, _guard_power_sample(current, old))
            sample = health.headroom_charger_reading(current)
            assert sample["last_reported"] == (current if enabled else old)
            health.record_headroom_review(1, current, {"action": "HOLD"})

        return SimpleNamespace(run=run, review_confirmed_ev=recheck)

    monkeypatch.setattr(app, "ForecastCoordinator", coordinator)

    def collector(**kw):
        raise RuntimeError("synthetic exit")

    monkeypatch.setattr(app.run_collector, "main", collector)
    with pytest.raises(RuntimeError, match="synthetic exit"):
        app._run(options)
    health_objects[0].record_headroom_review(2, current, {"action": "CHARGE_EV"})
    assert (
        health_objects[0].headroom_charger_reading(current)["last_reported"] < current
    )
    assert events == (["init", "start", "sample", "HOLD", "stop"] if enabled else [])


def test_guard_confirmation_cache_needs_current_success_and_expires_on_bad_review():
    health = AppHealth(900)
    slot = datetime(2026, 12, 11, 19, 5, tzinfo=UTC)
    created = slot + timedelta(seconds=20)
    now = slot + timedelta(minutes=1)
    health.set_headroom_consumer(lambda p: None, lambda at: {})

    def record(**changes):
        observed = dict(slot_utc=slot, observed_at_utc=slot, telemetry_is_healthy=True)
        packet = {
            "decision": {"created_at_utc": slot - timedelta(minutes=5), "id": 42},
            "review": {
                "observation": observed | changes,
                "created_at_utc": created,
                "charger_reading": {},
            },
        }
        health.record_headroom_review(
            42, created, {"action": "HOLD"}, confirmation_source=packet
        )

    record()
    assert health.confirmed_ev_input(now) is None
    health.record_success(SimpleNamespace(slot_utc=slot))
    for change in (
        {"slot_utc": slot - timedelta(minutes=5)},
        {"observed_at_utc": created + timedelta(seconds=1)},
        {"telemetry_is_healthy": False},
        {"reprocessed_at_utc": slot},
    ):
        record()
        frozen = health.confirmed_ev_input(now)
        assert json.loads(frozen)["review"]["created_at_utc"] == created.isoformat()
        assert "review" not in health.latest_headroom_review(42, now=now)
        record(**change)
        assert health.confirmed_ev_input(now) is None
    record()
    health.record_failure("database")
    assert health.confirmed_ev_input(now) is None


def test_guard_package_defaults_to_off_with_private_checkpoint_directory():
    package = Path("home_energy_optimiser")
    manifest = (package / "config.yaml").read_text(encoding="utf-8")
    labels = (package / "translations/en.yaml").read_text(encoding="utf-8")
    for field, default, schema in (
        ("ev_guard_enabled", "false", "bool"),
        ("ev_guard_notify_service", '""', "str"),
        ("ev_guard_charger_switch", '""', "str"),
    ):
        assert f"  {field}: {default}" in manifest.splitlines()
        assert f"  {field}: {schema}" in manifest.splitlines()
        assert f"  {field}:" in labels.splitlines()
    bootstrap = (package / "run.sh").read_text(encoding="utf-8")
    assert "install -d -o app -g app -m 0700 /data/ev-session" in bootstrap
    audit_path = _load_app_tool().EV_DECISION_LOG
    assert audit_path == Path("/data/ev-session/decisions.jsonl")


def test_morning_advisory_defaults_to_ev_only_until_sales_are_verified():
    from energy_optimizer.forecast_operations import ForecastOperationsConfig

    options = _options(
        forecast_operations_enabled=True,
        shadow_decisioning_enabled=True,
        solar_headroom_enabled=True,
    )
    assert options.solar_headroom_ev_only is True
    assert ForecastOperationsConfig().solar_headroom_ev_only is True
    assert _options(solar_headroom_ev_only=False).solar_headroom_ev_only is False
    manifest = Path("home_energy_optimiser/config.yaml").read_text(encoding="utf-8")
    assert "solar_headroom_ev_only: true" in manifest
    assert "solar_headroom_ev_only: bool" in manifest


def test_vehicle_target_is_explicit_and_separate_from_home_reserve():
    from datetime import time

    assert _options().vehicle_target is None
    target = _options(
        ev_target_percent=80,
        ev_usable_kwh=80.0,
        ev_weekday_departure="07:00",
        ev_weekend_departure="08:00",
    ).vehicle_target
    assert target.target_percent == 80
    assert target.usable_kwh == 80.0
    assert target.weekday_departure == time(7)
    assert target.weekend_departure == time(8)


@pytest.mark.parametrize(
    "updates",
    [
        {"ev_target_percent": 80},
        {"ev_usable_kwh": 80.0},
        {"ev_weekday_departure": "07:00"},
        {"ev_target_percent": 110, "ev_usable_kwh": 80.0},
        {
            "ev_target_percent": 80,
            "ev_usable_kwh": 80.0,
            "ev_weekend_departure": "25:00",
        },
    ],
)
def test_invalid_vehicle_target_settings_cannot_fall_back_to_unlimited_request(updates):
    with pytest.raises(ValueError):
        _options(**updates)


def _guard_power_sample(slot, reported):
    from energy_optimizer.models import HomeAssistantState

    return HomeAssistantState(
        entity_id="sensor.ev_charger_fixture_charging_power",
        state="6.6",
        attributes={"unit_of_measurement": "kW"},
        last_updated=slot,
        last_changed=slot,
        last_reported=reported,
    )


def test_guard_uses_same_power_and_new_report_only_for_current_collection():
    health = AppHealth(900)
    slot = datetime(2026, 12, 11, 19, tzinfo=UTC)
    now = slot + timedelta(seconds=20)
    old = slot - timedelta(hours=1)
    latest = now - timedelta(minutes=2)
    calls = []

    def provider(when):
        assert health._lock.acquire(blocking=False)
        health._lock.release()
        calls.append(when)
        return dict(
            slot_utc=slot, last_reported=latest, power=6600, unit="W", extra="omit"
        )

    health.set_headroom_consumer(lambda plan: None, provider)
    assert health.headroom_charger_reading(now) == {}
    assert not calls
    health.record_headroom_power(slot, _guard_power_sample(slot, old))
    assert health.headroom_charger_reading(now) == dict(
        slot_utc=slot, last_reported=latest, power=6.6, unit="kW"
    )
    assert health.headroom_charger_reading(slot + timedelta(minutes=5)) == {}
    assert calls == [now]
    health.set_headroom_consumer(None)
    assert health.headroom_charger_reading(now)["last_reported"] == old


@pytest.mark.parametrize(
    "bad",
    [
        {"power": 0},
        {"power": True},
        {"power": 6600.001},
        {"power": float("nan")},
        {"power": "6600"},
        {"unit": "Wh"},
        {"slot_utc": "2026-12-11T18:55:00+00:00"},
        {"last_reported": "2026-12-11T18:58:19+00:00"},
        {"last_reported": "2026-12-11T19:00:21+00:00"},
        {"last_reported": "2026-12-11T19:00:18"},
        {"last_reported": None},
    ],
)
def test_guard_rejects_conflicts_instead_of_falling_back_to_collector(bad):
    health = AppHealth(900)
    slot = datetime(2026, 12, 11, 19, tzinfo=UTC)
    now = slot + timedelta(seconds=20)
    health.record_headroom_power(
        slot, _guard_power_sample(slot, slot - timedelta(hours=1))
    )
    sample = dict(slot_utc=slot, last_reported=now, power=6600, unit="W") | bad
    health.set_headroom_consumer(lambda plan: None, lambda when: sample)
    assert health.headroom_charger_reading(now) == {}


def test_guard_rejects_missing_or_older_feedback_even_if_collector_is_current():
    health = AppHealth(900)
    now = datetime(2026, 12, 11, 19, tzinfo=UTC)
    health.record_headroom_power(now, _guard_power_sample(now, now))
    stale = dict(
        slot_utc=now, last_reported=now - timedelta(seconds=1), power=6600, unit="W"
    )

    def missing(when):
        raise RuntimeError("feedback unavailable")

    for provider in (lambda when: {}, lambda when: stale, missing):
        health.set_headroom_consumer(lambda plan: None, provider)
        assert health.headroom_charger_reading(now) == {}


def test_charger_evidence_is_private_and_scoped_to_one_collector_slot():
    from energy_optimizer.models import HomeAssistantState

    health = AppHealth(max_observation_age_seconds=900)
    slot = datetime(2026, 12, 11, 19, tzinfo=UTC)
    now = slot + timedelta(seconds=20)
    before = health.response(now=now)
    state = HomeAssistantState(
        entity_id="sensor.example_charging_power",
        state="6.6",
        attributes={"unit_of_measurement": "kW", "unrelated": "private"},
        last_updated=slot - timedelta(minutes=2),
        last_changed=slot - timedelta(minutes=2),
        last_reported=slot,
    )
    health.record_headroom_power(slot, state)
    assert health.headroom_charger_reading(now) == dict(
        slot_utc=slot, last_reported=slot, power=6.6, unit="kW"
    )
    assert health.response(now=now) == before
    assert health.headroom_charger_reading(slot + timedelta(minutes=5)) == {}
    health.record_headroom_power(slot, None)
    assert health.headroom_charger_reading(now) == {}


def test_health_response_contains_no_secrets_and_uses_age_threshold():
    health = AppHealth(max_observation_age_seconds=900)
    success = datetime(2026, 8, 10, 1, tzinfo=UTC)
    health.last_successful_collection_utc = success
    health.last_slot_utc = success
    health.collector = "healthy"
    status, payload = health.response(now=success + timedelta(seconds=901))
    assert status == 503
    assert payload["collector"] == "unhealthy"
    serialized = json.dumps(payload)
    assert "password" not in serialized.lower()
    assert "token" not in serialized.lower()
    assert "database_url" not in serialized.lower()


def test_health_tolerates_one_transient_failure():
    health = AppHealth(max_observation_age_seconds=900)
    now = datetime.now(UTC)
    health.record_failure("home_assistant")
    status, payload = health.response(now=now)
    assert status == 200
    assert payload["home_assistant"] == "healthy"
    health.record_failure("home_assistant")
    health.record_failure("home_assistant")
    status, payload = health.response(now=now)
    assert status == 503
    assert payload["home_assistant"] == "unhealthy"


def test_forecast_health_is_separate_from_collector_health():
    health = AppHealth(max_observation_age_seconds=900)
    now = datetime.now(UTC)
    health.configure_forecast_scheduler(enabled=True, next_run=now)
    health.record_forecast_failure(reserve=True)
    status, payload = health.response(now=now)
    assert status == 200
    assert payload["collector"] == "healthy"
    assert payload["forecast_scheduler"] == "warning"
    assert payload["reserve_scheduler"] == "warning"
    health.record_forecast_failure(reserve=True)
    health.record_forecast_failure(reserve=True)
    status, payload = health.response(now=now)
    assert status == 200
    assert payload["forecast_scheduler"] == "degraded"


def test_windows_environment_configuration_remains_unchanged(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://homeassistant.local:8123")
    monkeypatch.setenv("HA_TOKEN", "windows-token")
    config = load_config(env_file=None)
    assert config.ha_url == "http://homeassistant.local:8123"
    assert config.ha_token == "windows-token"


def test_app_client_has_no_home_assistant_write_methods():
    source = Path("src/energy_optimizer/home_assistant.py").read_text(encoding="utf-8")
    lowered = source.lower()
    for method in (".post(", ".put(", ".patch(", ".delete("):
        assert method not in lowered


def test_app_manifest_uses_least_privilege_and_watchdog():
    manifest = Path("home_energy_optimiser/config.yaml").read_text(encoding="utf-8")
    assert "homeassistant_api: true" in manifest
    assert "watchdog: http://[HOST]:[PORT:8099]/health" in manifest
    assert "boot: auto" in manifest
    assert "ingress: true" in manifest
    assert "ingress_port: 8099" in manifest
    assert "panel_admin: true" in manifest
    assert "panel_icon: mdi:home-lightning-bolt" in manifest
    assert "panel_title: Energy Optimiser" in manifest
    assert "stage: experimental" in manifest
    assert "ports:" not in manifest
    for forbidden in (
        "hassio_api: true",
        "host_network",
        "privileged",
        "docker_api",
        "map:",
        "devices:",
        "SYS_ADMIN",
        "NET_ADMIN",
    ):
        assert forbidden not in manifest


def test_app_patch_versions_are_consistent():
    from energy_optimizer import __version__

    manifest = Path("home_energy_optimiser/config.yaml").read_text(encoding="utf-8")
    dockerfile = Path("home_energy_optimiser/Dockerfile").read_text(encoding="utf-8")
    project = Path("pyproject.toml").read_text(encoding="utf-8")
    assert APP_VERSION == __version__ == "0.8.21"
    assert f'version: "{APP_VERSION}"' in manifest
    assert f"ARG BUILD_VERSION={APP_VERSION}" in dockerfile
    assert f"ARG APP_SOURCE_REF=v{APP_VERSION}" in dockerfile
    assert f'version = "{APP_VERSION}"' in project
    workflow = Path(".github/workflows/release-validation.yml").read_text(
        encoding="utf-8"
    )
    assert f"--build-arg BUILD_VERSION={APP_VERSION}" in workflow
    assert set(re.findall(r"home-energy-release:([\d.]+)", workflow)) == {APP_VERSION}
    constraints = Path("requirements-runtime.txt").read_text(encoding="utf-8")
    assert '"websockets>=15,<17"' in project
    assert "websockets==15.0.1" in constraints.splitlines()


def test_app_launcher_execs_existing_collector_without_restart_loop():
    launcher = Path("home_energy_optimiser/run.sh").read_text(encoding="utf-8")
    assert "exec gosu app:app python tools/run_home_assistant_app.py" in launcher
    assert 'export HOME_ENERGY_APP_OPTIONS_PATH="${runtime_options}"' in launcher
    assert "while" not in launcher


def test_container_validator_forces_network_none(monkeypatch):
    from tools import test_home_assistant_app_container as validator

    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    validator.docker("run", "--rm", "synthetic-image")
    assert calls == [["docker", "run", "--network", "none", "--rm", "synthetic-image"]]


@pytest.mark.parametrize("network", [["--network", "bridge"], ["--network=host"]])
def test_container_validator_rejects_network_override(monkeypatch, network):
    from tools import test_home_assistant_app_container as validator

    def forbidden(*args, **kwargs):
        raise AssertionError("Network override reached Docker")

    monkeypatch.setattr(validator.subprocess, "run", forbidden)
    with pytest.raises(ValueError, match="network none"):
        validator.docker("run", *network, "synthetic-image")


def test_app_bootstrap_copies_options_without_modifying_supervisor_file():
    launcher = Path("home_energy_optimiser/run.sh").read_text(encoding="utf-8")
    assert 'source_options="/data/options.json"' in launcher
    assert 'runtime_options="${runtime_dir}/options.json"' in launcher
    assert 'install -o app -g app -m 0600 "${source_options}"' in launcher
    assert "chmod" not in launcher
    assert "chown" not in launcher
    assert 'rm -f -- "${source_options}"' not in launcher


def test_privilege_drop_preserves_environment_and_exec_signal_delivery():
    launcher = Path("home_energy_optimiser/run.sh").read_text(encoding="utf-8")
    assert "env -i" not in launcher
    assert "exec su " not in launcher
    assert 'exec gosu app:app "$@"' in launcher
    assert "exec gosu app:app python" in launcher


def test_container_validation_avoids_shell_quoted_probe_commands():
    validator = Path("tools/test_home_assistant_app_container.py").read_text(
        encoding="utf-8"
    )
    assert '"sh",' not in validator
    assert '"python", "-c"' not in validator
    assert 'probe = """' not in validator
    assert "container_app_probe.py" in validator


def test_dockerignore_excludes_sensitive_artifacts():
    ignored = Path("home_energy_optimiser/.dockerignore").read_text(encoding="utf-8")
    for pattern in (
        ".env",
        "*.db",
        "*.sqlite*",
        "*.dump",
        "*.sql",
        "*.pem",
        "*.key",
        "data",
        "logs",
        "captures",
        "exports",
        ".git",
    ):
        assert pattern in ignored.splitlines()


def test_root_gitignore_excludes_local_secrets_and_backups():
    ignored = Path(".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in (
        ".env",
        ".env.*",
        "data/*.db",
        "data/*.sqlite*",
        "data/backups/",
        "data/exports/",
        "logs/",
        "captures/",
        "*.dump",
        "*.sql",
        "*.pem",
        "*.key",
    ):
        assert pattern in ignored
    assert "!.env.example" in ignored


def test_docker_image_uses_root_only_for_bootstrap_then_drops_privileges():
    dockerfile = Path("home_energy_optimiser/Dockerfile").read_text(encoding="utf-8")
    assert "gosu" in dockerfile
    assert "groupadd --gid 10001 app" in dockerfile
    assert "useradd --uid 10001 --gid 10001" in dockerfile
    assert "USER 0:0" in dockerfile
    assert "SUPERVISOR_TOKEN" not in dockerfile
    assert "DATABASE_URL" not in dockerfile


def test_app_page_documentation_and_changelog_are_packaged():
    app_directory = Path("home_energy_optimiser")
    changelog = app_directory / "CHANGELOG.md"
    documentation = app_directory / "DOCS.md"
    assert changelog.is_file()
    assert documentation.is_file()
    changelog_text = changelog.read_text(encoding="utf-8")
    assert "## 0.5.2" in changelog_text
    assert "## 0.4.1" in changelog_text
    assert "## 0.4.0" in changelog_text
    assert "## 0.3.1" in changelog_text
    assert "## 0.3.0" in changelog_text


def test_app_documentation_contains_only_placeholder_connection_details():
    documentation = Path("home_energy_optimiser/DOCS.md").read_text(encoding="utf-8")
    private_ipv4 = re.compile(
        r"\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
        r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})\b"
    )
    credential_url = re.compile(r"[a-z][a-z0-9+.-]*://[^\s/:]+:[^\s/@]+@", re.I)
    secret_assignment = re.compile(
        r"(?:db_password|ha_token)\s*[:=]\s*['\"]?[^\s<'\"]+", re.I
    )
    assert "YOUR_NAS_HOST" in documentation
    assert not private_ipv4.search(documentation)
    assert not credential_url.search(documentation)
    assert not secret_assignment.search(documentation)
    assert "-----BEGIN PRIVATE KEY-----" not in documentation


def test_home_assistant_image_label_uses_app_type():
    dockerfile = Path("home_energy_optimiser/Dockerfile").read_text(encoding="utf-8")
    assert 'io.hass.type="app"' in dockerfile
    assert 'io.hass.type="addon"' not in dockerfile


def test_app_package_contains_no_sensitive_artifacts():
    app_directory = Path("home_energy_optimiser")
    forbidden_names = {
        ".env",
        "backups",
        "captures",
        "credentials",
        "data",
        "exports",
        "logs",
        "secrets",
    }
    forbidden_suffixes = {
        ".backup",
        ".bak",
        ".db",
        ".dump",
        ".jsonl",
        ".key",
        ".p12",
        ".pem",
        ".pfx",
        ".sql",
        ".sqlite",
        ".sqlite3",
    }
    offenders = [
        path
        for path in app_directory.rglob("*")
        if path.name.lower() in forbidden_names
        or path.name.lower().startswith(".env.")
        or (path.is_file() and path.suffix.lower() in forbidden_suffixes)
    ]
    assert offenders == []

    sensitive_content = re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
        r"\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
        r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})\b|"
        r"[a-z][a-z0-9+.-]*://[^\s/:]+:[^\s/@]+@|"
        r"\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bAKIA[A-Z0-9]{16}\b",
        re.I,
    )
    content_offenders = [
        path
        for path in app_directory.rglob("*")
        if path.is_file() and sensitive_content.search(path.read_text(encoding="utf-8"))
    ]
    assert content_offenders == []
