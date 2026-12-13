import json
import os
from types import SimpleNamespace

import pytest

from energy_optimizer import ai_app
from energy_optimizer.ai_app import app_ai_environment
from energy_optimizer.ai_integration import AISettings, local_status


def bundle(tmp_path, **updates):
    values = {"enabled": True, "base_url": "https://panel.example.invalid:8789"}
    values.update(updates)
    (tmp_path / "connection.json").write_text(json.dumps(values))
    for name in ("runtime-production.key", "ca.crt", "client.crt", "client.key"):
        (tmp_path / name).touch()
    return tmp_path


def test_absent_optional_bundle_does_not_block_app(tmp_path):
    env = app_ai_environment(tmp_path)
    assert local_status(env)["enabled"] is False
    assert local_status(env)["configuration"] == "valid"


def test_production_bundle_uses_only_fixed_scoped_files(tmp_path):
    env = app_ai_environment(bundle(tmp_path), tmp_path / "status.json")
    settings = AISettings.from_environment(env)
    assert settings.environment == "production"
    assert settings.key_file == tmp_path / "runtime-production.key"
    assert settings.ca_file == tmp_path / "ca.crt"
    assert settings.cert_key_file == tmp_path / "client.key"
    assert settings.status_file == tmp_path / "status.json"
    assert settings.enabled


@pytest.mark.parametrize(
    "updates",
    [
        {"enabled": "true"},
        {"base_url": "http://127.0.0.1:8787"},
        {"base_url": "https://secret:password@panel.example.invalid"},
        {"base_url": 123},
        {"key_file": "build-development.key"},
        {"environment": "development"},
        {"SUPERVISOR_TOKEN": "must-not-escape"},
    ],
)
def test_bad_optional_configuration_is_visible_not_fatal(tmp_path, updates):
    env = app_ai_environment(bundle(tmp_path, **updates))
    assert env == {"ENERGY_AI_ENABLED": "invalid"}
    assert local_status(env)["configuration"] == "invalid"
    assert not local_status(env)["enabled"]


@pytest.mark.parametrize("content", ["bad", "[]", "x" * 4097, '{"enabled":'])
def test_unreadable_configuration_never_exposes_content(tmp_path, content):
    (tmp_path / "connection.json").write_text(content)
    assert app_ai_environment(tmp_path) == {"ENERGY_AI_ENABLED": "invalid"}


def test_disabled_bundle_does_not_require_credentials(tmp_path):
    bundle(tmp_path, enabled=False)
    (tmp_path / "runtime-production.key").unlink()
    assert app_ai_environment(tmp_path) == {"ENERGY_AI_ENABLED": "false"}


def test_build_key_cannot_replace_missing_runtime_key(tmp_path):
    bundle(tmp_path)
    (tmp_path / "runtime-production.key").rename(tmp_path / "build-development.key")
    assert app_ai_environment(tmp_path) == {"ENERGY_AI_ENABLED": "invalid"}


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_nonregular_configuration_is_rejected_before_open(tmp_path, monkeypatch, kind):
    config = tmp_path / "connection.json"
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("This platform does not support named pipes on the filesystem")
        os.mkfifo(config)
    else:
        config.mkdir()

    def unexpected_open(_path):
        pytest.fail("Attempted to open a nonregular configuration file")

    monkeypatch.setattr(ai_app, "_read_configuration", unexpected_open)
    assert app_ai_environment(tmp_path) == {"ENERGY_AI_ENABLED": "invalid"}


@pytest.mark.parametrize(
    ("uid", "gid", "mode", "expected"),
    [
        (0, 10001, 0o440, True),
        (10001, 10001, 0o440, False),
        (0, 0, 0o440, False),
        (0, 10001, 0o644, False),
        (0, 10001, 0o460, False),
    ],
)
def test_discovery_permissions_match_root_owner_app_group_and_mode(
    uid, gid, mode, expected
):
    metadata = SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=mode)
    assert ai_app._private_permissions(metadata, 0o440) is expected


@pytest.mark.parametrize("invalid_entry", [None, 0, 1, 2, 3, 4, 5])
def test_production_discovery_checks_every_bundle_entry(
    tmp_path, monkeypatch, invalid_entry
):
    directory = bundle(tmp_path, discovery_only=True)
    monkeypatch.setattr(ai_app, "APP_AI_DIRECTORY", directory)
    modes = []

    def check_permissions(_metadata, mode):
        index = len(modes)
        modes.append(mode)
        return index != invalid_entry

    monkeypatch.setattr(ai_app, "_private_permissions", check_permissions)
    environment = app_ai_environment(directory)
    expected_modes = [0o750] + [0o440] * 5
    if invalid_entry is None:
        assert environment["ENERGY_AI_DISCOVERY_ONLY"] == "true"
        assert modes == expected_modes
    else:
        assert environment == {"ENERGY_AI_ENABLED": "invalid"}
        assert modes == expected_modes[: invalid_entry + 1]


def test_legacy_app_bundle_does_not_use_discovery_permissions(tmp_path, monkeypatch):
    directory = bundle(tmp_path)
    monkeypatch.setattr(ai_app, "APP_AI_DIRECTORY", directory)
    monkeypatch.setattr(ai_app, "_private_permissions", lambda *_: False)
    assert app_ai_environment(directory)["ENERGY_AI_DISCOVERY_ONLY"] == "false"
