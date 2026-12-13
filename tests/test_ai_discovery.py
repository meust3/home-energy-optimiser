import asyncio
import sys
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID

import pytest

from energy_optimizer import ai_discovery
from energy_optimizer.ai_app import app_ai_environment
from energy_optimizer.ai_integration import (
    AIFailure,
    AISettings,
    AIUnavailable,
    discovery_origin,
    local_status,
)
from energy_optimizer.ai_panel import EnergyPanelAdapter, manual_check

PRINCIPAL = "b6329c99-ba8c-4b47-8ebe-07801eecba87"


@pytest.fixture
def app_settings(tmp_path):
    (tmp_path / "connection.json").write_text(
        '{"enabled":true,"base_url":"https://example.invalid:8789","discovery_only":true}'
    )
    for name in ("runtime-production.key", "ca.crt", "client.crt", "client.key"):
        (tmp_path / name).touch()
    env = app_ai_environment(tmp_path, tmp_path / "status.json")
    return env, AISettings.from_environment(env)


@pytest.fixture
def replies():
    identity = {
        "contract_version": "1.0.0",
        "project": "home-energy",
        "principal": PRINCIPAL,
    }
    health = dict(
        identity,
        status="ready",
        database="reachable",
        grant={
            "version": 1,
            "caller": "application_backend",
            "environment": "production",
            "scopes": ["health:read", "capabilities:read"],
            "features": [],
        },
    )
    capabilities = dict(
        identity,
        caller="application_backend",
        environment="production",
        paused=False,
        cloud_fallback=False,
        tools=[
            {
                "id": "integration-health",
                "scope": "health:read",
                "side_effect": "read_only",
            },
            {
                "id": "integration-capabilities",
                "scope": "capabilities:read",
                "side_effect": "read_only",
            },
        ],
        capabilities=[
            {
                "profile": "bounded-local",
                "execution": "local",
                "implemented": True,
                "authorised": False,
                "policy_enabled": False,
                "credential_ready": True,
                "health": {"ready": False},
            }
        ],
        tasks=[{"authorised": False, "policy_enabled": True, "cloud_fallback": False}],
    )
    return health, capabilities


def test_opt_in_discovery_receipt_without_sdk_and_no_automatic_call(
    app_settings, replies, monkeypatch
):
    env, settings = app_settings
    calls = []

    async def transport(actual):
        calls.append(actual)
        return replies

    async def forbidden(_settings):
        pytest.fail("SDK connection attempted")

    monkeypatch.setitem(sys.modules, "panel_client", None)
    monkeypatch.setattr(ai_discovery, "read_discovery", transport)
    assert local_status(env)["connection_mode"] == "read_only"
    assert local_status(env)["last_explicit_check"] is None
    assert calls == []
    result = asyncio.run(
        EnergyPanelAdapter(settings, client_factory=forbidden).discover()
    )
    assert result.sdk_version is None
    assert result.principal is None
    assert (
        result.transport_authenticated
        and not result.permission
        and not result.policy_enabled
    )
    assert not settings.status_file.exists()
    asyncio.run(manual_check(settings))
    status = local_status(env)
    assert status["last_explicit_check"]["historical_snapshot"] is True
    assert "principal" not in status["last_explicit_check"]
    assert PRINCIPAL not in settings.status_file.read_text()
    assert status["last_explicit_check"]["local_diagnostic"] == "not_run"
    assert status["latest_manual_live_test"] is None
    assert calls == [settings, settings]
    assert (
        local_status(dict(env, ENERGY_AI_DISCOVERY_ONLY="false"))["last_explicit_check"]
        is None
    )


@pytest.mark.parametrize(
    ("side", "path", "value", "failure"),
    [
        (0, ("grant", "version"), True, AIFailure.POLICY_DENIED),
        (
            0,
            ("grant", "scopes"),
            ["health:read", "capabilities:read", "decisions:local"],
            AIFailure.POLICY_DENIED,
        ),
        (
            0,
            ("grant", "scopes"),
            ["health:read", "health:read", "capabilities:read"],
            AIFailure.POLICY_DENIED,
        ),
        (0, ("grant", "features"), ["diagnostic"], AIFailure.POLICY_DENIED),
        (0, ("grant", "synthetic_only"), False, AIFailure.POLICY_DENIED),
        (0, ("grant", "caller"), "build_agent", AIFailure.INVALID_RESPONSE),
        (1, ("project",), "home-finance", AIFailure.INVALID_RESPONSE),
        (1, ("environment",), "development", AIFailure.AUTHENTICATION),
        (
            1,
            ("principal",),
            "a3d68251-6f46-4c0e-bfd9-d485407fc3b6",
            AIFailure.AUTHENTICATION,
        ),
        (1, ("paused",), True, AIFailure.POLICY_DENIED),
        (1, ("cloud_fallback",), True, AIFailure.INVALID_RESPONSE),
        (1, ("capabilities", 0, "authorised"), True, AIFailure.POLICY_DENIED),
        (1, ("capabilities", 0, "policy_enabled"), True, AIFailure.POLICY_DENIED),
        (1, ("tasks", 0, "authorised"), True, AIFailure.POLICY_DENIED),
        (1, ("tasks", 0, "cloud_fallback"), True, AIFailure.POLICY_DENIED),
        (1, ("tools", 0, "side_effect"), "write", AIFailure.POLICY_DENIED),
        (1, ("tools", 0, "authorised"), True, AIFailure.POLICY_DENIED),
    ],
)
def test_rejects_non_discovery_metadata(
    app_settings, replies, monkeypatch, side, path, value, failure
):
    responses = deepcopy(replies)
    target = responses[side]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    async def transport(_settings):
        return responses

    monkeypatch.setattr(ai_discovery, "read_discovery", transport)
    report = asyncio.run(manual_check(app_settings[1]))
    assert report.failure is failure
    assert not report.transport_authenticated


def test_read_only_mode_blocks_other_adapter_methods_before_network(
    app_settings, monkeypatch
):
    async def forbidden(_settings):
        pytest.fail("Network attempted")

    adapter = EnergyPanelAdapter(app_settings[1], client_factory=forbidden)
    monkeypatch.setattr(ai_discovery, "read_discovery", forbidden)
    operation = UUID(PRINCIPAL)

    async def check():
        for method, args, kwargs in (
            (adapter.diagnose_local, (operation,), {}),
            (adapter.review_synthetic_case, ("fixture", operation), {}),
            (
                adapter.review_jev_evaluation_case,
                ("fixture",),
                {
                    "operation_id": operation,
                    "experiment_id": operation,
                    "manifest_sha256": "0" * 64,
                },
            ),
            (adapter.generate, ("fixture", "fixture"), {}),
            (
                adapter.invoke_tool,
                ("explicit-local-decision",),
                {"operation_id": operation},
            ),
        ):
            with pytest.raises(AIUnavailable) as error:
                await method(*args, **kwargs)
            assert error.value.reason is AIFailure.POLICY_DENIED

    asyncio.run(check())


@pytest.mark.parametrize(
    ("status", "codec", "body", "expected"),
    [
        (200, "identity", b'{"ok":true}', None),
        (302, "identity", b"{}", AIFailure.UNAVAILABLE),
        (401, "identity", b"{}", AIFailure.AUTHENTICATION),
        (403, "identity", b"{}", AIFailure.POLICY_DENIED),
        (200, "gzip", b"{}", AIFailure.INVALID_RESPONSE),
        (
            200,
            "identity",
            b"x" * (ai_discovery.RESPONSE_LIMIT + 1),
            AIFailure.INVALID_RESPONSE,
        ),
    ],
    ids=["ok", "redirect", "unauthorized", "forbidden", "encoded", "oversize"],
)
def test_transport_uses_exact_get_and_bounds_response(
    monkeypatch, status, codec, body, expected
):
    calls = []

    class Response:
        headers = SimpleNamespace(get_content_type=lambda: "application/json")

        def __enter__(self):
            self.status = status
            return self

        def __exit__(self, *_args):
            pass

        def getheader(self, name, default):
            assert name == "Content-Encoding"
            return codec

        def read(self, size):
            assert size == ai_discovery.RESPONSE_LIMIT + 1
            return body[:size]

    class Connection:
        sock = SimpleNamespace(settimeout=lambda _: None)

        def __init__(self, host, port, *, context, timeout):
            assert (host, port, context, timeout) == ("example.invalid", 8789, "tls", 2)

        def connect(self):
            pass

        def request(self, method, path, *, headers):
            calls.append((method, path))
            assert headers["Accept-Encoding"] == "identity"
            assert headers["Authorization"] == "Bearer fixture"

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(ai_discovery.http.client, "HTTPSConnection", Connection)
    path = ai_discovery.ROUTES[0]

    def request():
        return ai_discovery._request(
            "example.invalid", 8789, "tls", 2, 8, "fixture", path
        )

    if expected is None:
        assert request() == {"ok": True}
    else:
        with pytest.raises(AIUnavailable) as error:
            request()
        assert error.value.reason is expected
    assert calls == [("GET", "/v1/integration/health")]


def test_total_deadline_kills_transport_worker(app_settings, monkeypatch):
    from dataclasses import replace

    calls = []

    class Process:
        returncode = None

        async def communicate(self, data=None):
            if data is not None:
                await asyncio.sleep(5)
            return b"", b""

        def kill(self):
            calls.append("kill")
            self.returncode = -1

    async def launch(*args, **kwargs):
        assert args[-1] == "energy_optimizer.ai_discovery"
        assert "ENERGY_AI_PRIVATE_FIXTURE" not in kwargs["env"]
        assert "HTTPS_PROXY" not in kwargs["env"]
        return Process()

    monkeypatch.setenv("ENERGY_AI_PRIVATE_FIXTURE", "fixture")
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example.invalid")
    monkeypatch.setattr(ai_discovery.asyncio, "create_subprocess_exec", launch)
    settings = replace(
        app_settings[1],
        total_timeout_seconds=0.03,
        connect_timeout_seconds=0.02,
        read_timeout_seconds=0.02,
    )
    result = asyncio.run(manual_check(settings))
    assert result.failure is AIFailure.TIMEOUT
    assert calls == ["kill"]


@pytest.mark.parametrize("flag", [False, 0, "true", None])
def test_discovery_flag_requires_explicit_literal_true(tmp_path, flag):
    import json

    (tmp_path / "connection.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "base_url": "https://example.invalid",
                "discovery_only": flag,
            }
        )
    )
    for name in ("runtime-production.key", "ca.crt", "client.crt", "client.key"):
        (tmp_path / name).touch()
    assert app_ai_environment(tmp_path) == {"ENERGY_AI_ENABLED": "invalid"}


def test_cli_does_not_accept_decide_in_read_only_mode(
    app_settings, monkeypatch, capsys
):
    from energy_optimizer import ai_app, ai_panel
    from tools import ai_diagnostic

    monkeypatch.setattr(ai_app, "app_ai_environment", lambda: app_settings[0])
    monkeypatch.setattr(
        ai_panel,
        "manual_check",
        lambda *_: pytest.fail("Discovery or inference attempted"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["ai_diagnostic", "--app-runtime", "--decide", "--operation-id", PRINCIPAL],
    )
    assert ai_diagnostic.main() == 2
    assert capsys.readouterr().out.strip() == '{"failure": "policy_denied"}'


@pytest.mark.parametrize(
    "origin",
    [
        "https://example.invalid:0",
        "https://example.invalid:",
        "https://example.invalid:65536",
        "https://[::1]extra",
        "https://@example.invalid",
        "https://example.invalid?",
        "https://example.invalid#",
        "https://exa%6dple.invalid",
        "https://example.invalid\\@other.invalid",
        "https://example.invalid/path",
        "http://example.invalid",
    ],
)
def test_discovery_rejects_malformed_or_non_https_authority(origin):
    with pytest.raises(ValueError):
        discovery_origin(origin)


@pytest.mark.parametrize("valid_grant", [True, False])
def test_transport_validates_grant_before_capabilities(
    app_settings, replies, monkeypatch, valid_grant
):
    settings = app_settings[1]
    settings.key_file.write_text("fixture")
    if not valid_grant:
        replies[0]["grant"]["scopes"].append("generation:invoke")
    calls = []

    class Context:
        def __init__(self, protocol):
            assert protocol == ai_discovery.ssl.PROTOCOL_TLS_CLIENT

        def load_verify_locations(self, *, cafile):
            assert cafile == str(settings.ca_file)

        def load_cert_chain(self, certfile, keyfile, *, password):
            assert (certfile, keyfile, password) == (
                str(settings.cert_file),
                str(settings.cert_key_file),
                b"",
            )

    def request(*args):
        path = args[-1]
        calls.append(path)
        return replies[ai_discovery.ROUTES.index(path)]

    monkeypatch.setattr(ai_discovery.ssl, "SSLContext", Context)
    monkeypatch.setattr(ai_discovery, "_request", request)
    config = {
        "base_url": settings.base_url,
        "key_file": str(settings.key_file),
        "ca_file": str(settings.ca_file),
        "cert_file": str(settings.cert_file),
        "cert_key_file": str(settings.cert_key_file),
        "connect_timeout_seconds": 2,
        "read_timeout_seconds": 8,
    }
    if valid_grant:
        assert ai_discovery._fetch(config) == list(replies)
        assert calls == list(ai_discovery.ROUTES)
    else:
        with pytest.raises(AIUnavailable) as error:
            ai_discovery._fetch(config)
        assert error.value.reason is AIFailure.POLICY_DENIED
        assert calls == [ai_discovery.ROUTES[0]]

    # An otherwise valid trimmed prefix never substitutes for an oversized file.
    settings.key_file.write_bytes(b"fixture" + b" " * 194)
    calls.clear()
    with pytest.raises(AIUnavailable) as error:
        ai_discovery._fetch(config)
    assert error.value.reason is AIFailure.AUTHENTICATION
    assert calls == []


@pytest.mark.parametrize("indices", [[], [0], [1], [0, 0], [0, 1, 1]])
def test_read_only_catalogue_requires_exactly_one_of_both_tools(
    app_settings, replies, monkeypatch, indices
):
    catalogue = replies[1]
    catalogue["tools"] = [catalogue["tools"][index] for index in indices]

    async def transport(_settings):
        return replies

    monkeypatch.setattr(ai_discovery, "read_discovery", transport)
    report = asyncio.run(manual_check(app_settings[1]))
    assert report.failure is AIFailure.POLICY_DENIED


@pytest.mark.parametrize(
    "duplicate",
    [
        '"discovery_only":false',
        '"enabled":false',
        '"base_url":"https://previous.invalid"',
    ],
)
def test_duplicate_protected_bundle_keys_are_invalid(tmp_path, duplicate):
    (tmp_path / "connection.json").write_text(
        "{"
        + duplicate
        + ',"enabled":true,"base_url":"https://example.invalid","discovery_only":true}'
    )
    for name in ("runtime-production.key", "ca.crt", "client.crt", "client.key"):
        (tmp_path / name).touch()
    assert app_ai_environment(tmp_path) == {"ENERGY_AI_ENABLED": "invalid"}
