"""Explicit discovery transport for the production App, independent of the SDK."""

import asyncio
import http.client
import json
import os
import ssl
import sys
from contextlib import suppress
from pathlib import Path

from energy_optimizer.ai_integration import (
    AIFailure,
    AISettings,
    AIUnavailable,
    discovery_origin,
)
from energy_optimizer.ai_panel import read_only_health

ROUTES = ("/v1/integration/health", "/v1/integration/capabilities")
RESPONSE_LIMIT = 65536


def _unique_fields(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Repeated response field")
        result[name] = value
    return result


def _request(host, port, context, connect_timeout, read_timeout, bearer, path):
    connection = http.client.HTTPSConnection(
        host, port, context=context, timeout=connect_timeout
    )
    try:
        connection.connect()
        connection.sock.settimeout(read_timeout)
        connection.request(
            "GET",
            path,
            headers={
                "Authorization": "Bearer " + bearer,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Connection": "close",
            },
        )
        with connection.getresponse() as response:
            if response.status == 401:
                raise AIUnavailable(AIFailure.AUTHENTICATION)
            if response.status in {403, 429}:
                raise AIUnavailable(AIFailure.POLICY_DENIED)
            if response.status != 200:
                raise AIUnavailable(AIFailure.UNAVAILABLE)
            if (
                response.getheader("Content-Encoding", "identity").lower() != "identity"
                or response.headers.get_content_type() != "application/json"
            ):
                raise AIUnavailable(AIFailure.INVALID_RESPONSE)
            body = response.read(RESPONSE_LIMIT + 1)
            if len(body) > RESPONSE_LIMIT:
                raise AIUnavailable(AIFailure.INVALID_RESPONSE)
            value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
            if not isinstance(value, dict):
                raise AIUnavailable(AIFailure.INVALID_RESPONSE)
            return value
    finally:
        connection.close()


def _fetch(config):
    try:
        origin = discovery_origin(config["base_url"])
        key_file = Path(config["key_file"])
        if key_file.name != "runtime-production.key":
            raise ValueError("Invalid credential slot")
        with key_file.open("rb") as stream:
            bearer = stream.read(201)
        key = bearer.decode("ascii").strip()
        if (
            len(bearer) > 200
            or not 1 <= len(key) <= 193
            or any(not 33 <= ord(char) <= 126 for char in key)
        ):
            raise ValueError("Invalid bearer")
        # This context trusts only the bundle CA and never enables TLS key logging.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=config["ca_file"])
        context.load_cert_chain(
            config["cert_file"], config["cert_key_file"], password=b""
        )
    except (OSError, ValueError):
        raise AIUnavailable(AIFailure.AUTHENTICATION) from None

    replies = []
    for path in ROUTES:
        response = _request(
            origin.hostname,
            origin.port,
            context,
            config["connect_timeout_seconds"],
            config["read_timeout_seconds"],
            key,
            path,
        )
        if path == ROUTES[0]:
            read_only_health(response)
        replies.append(response)
    return replies


def _run_worker():
    try:
        config = json.load(sys.stdin)
        result = json.dumps(
            _fetch(config), ensure_ascii=False, allow_nan=False
        ).encode()
        if len(result) > 2 * RESPONSE_LIMIT + 16:
            raise AIUnavailable(AIFailure.INVALID_RESPONSE)
    except AIUnavailable as exc:
        return _write_failure(exc.reason)
    except ssl.SSLError:
        return _write_failure(AIFailure.AUTHENTICATION)
    except TimeoutError:
        return _write_failure(AIFailure.TIMEOUT)
    except (ValueError, TypeError, RecursionError, http.client.HTTPException):
        return _write_failure(AIFailure.INVALID_RESPONSE)
    except OSError:
        return _write_failure(AIFailure.UNAVAILABLE)
    sys.stdout.buffer.write(result)


def _write_failure(reason):
    sys.stdout.buffer.write(json.dumps({"failure": reason.value}).encode())


async def read_discovery(settings: AISettings):
    """Fetch only the two catalogue reads; the enclosing deadline kills the worker."""
    inputs = {
        "base_url": settings.base_url,
        "key_file": str(settings.key_file),
        "ca_file": str(settings.ca_file),
        "cert_file": str(settings.cert_file),
        "cert_key_file": str(settings.cert_key_file),
        "connect_timeout_seconds": settings.connect_timeout_seconds,
        "read_timeout_seconds": settings.read_timeout_seconds,
    }
    env = {
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.name == "nt" and "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "energy_optimizer.ai_discovery",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )
    try:
        output, _ = await process.communicate(json.dumps(inputs).encode())
    except asyncio.CancelledError:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await process.communicate()
        raise

    if process.returncode or len(output) > 2 * RESPONSE_LIMIT + 16:
        raise AIUnavailable(AIFailure.UNAVAILABLE)
    try:
        value = json.loads(output)
        if isinstance(value, dict) and set(value) == {"failure"}:
            raise AIUnavailable(AIFailure(value["failure"]))
        if (
            isinstance(value, list)
            and len(value) == 2
            and all(isinstance(item, dict) for item in value)
        ):
            return value[0], value[1]
    except (ValueError, TypeError, RecursionError):
        pass
    raise AIUnavailable(AIFailure.INVALID_RESPONSE)


if __name__ == "__main__":
    _run_worker()
