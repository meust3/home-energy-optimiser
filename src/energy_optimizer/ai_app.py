"""Optional production App configuration. Reading it performs no network I/O."""

import json
import os
import stat
from pathlib import Path

from energy_optimizer.ai_integration import AISettings

APP_AI_DIRECTORY = Path("/data/ai-control-panel")
APP_AI_STATUS = Path("/run/home-energy-optimiser/ai-status.json")


def _unique_configuration(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate Energy AI configuration field")
    return values


def _read_configuration(path: Path) -> tuple[bytes, os.stat_result]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Invalid Energy AI configuration file")
        return stream.read(4097), metadata


def _private_permissions(metadata: os.stat_result, mode: int) -> bool:
    return (
        metadata.st_uid == 0
        and metadata.st_gid == 10001
        and stat.S_IMODE(metadata.st_mode) == mode
    )


def app_ai_environment(
    directory: Path = APP_AI_DIRECTORY,
    status_file: Path = APP_AI_STATUS,
) -> dict[str, str]:
    """Load the separately installed Energy bundle without affecting core startup.

    The App always uses its production slot. Neither credentials nor arbitrary
    environment overrides belong in Supervisor options or browser configuration.
    Invalid optional configuration is visible in status, never a startup error.
    """
    disabled = {"ENERGY_AI_ENABLED": "false"}
    invalid = {"ENERGY_AI_ENABLED": "invalid"}
    try:
        try:
            directory_metadata = directory.lstat()
        except FileNotFoundError:
            return disabled
        if not stat.S_ISDIR(directory_metadata.st_mode):
            return invalid
        config = directory / "connection.json"
        try:
            config_metadata = config.lstat()
        except FileNotFoundError:
            return disabled
        if not stat.S_ISREG(config_metadata.st_mode):
            return invalid
        raw, config_metadata = _read_configuration(config)
        if len(raw) > 4096:
            return invalid
        values = json.loads(raw, object_pairs_hook=_unique_configuration)
        if not isinstance(values, dict) or set(values) not in (
            {"enabled", "base_url"},
            {"enabled", "base_url", "discovery_only"},
        ):
            return invalid
        if "discovery_only" in values and values["discovery_only"] is not True:
            return invalid
        if type(values["enabled"]) is not bool:
            return invalid
        if not values["enabled"]:
            return disabled
        if not isinstance(values["base_url"], str) or not values["base_url"].startswith(
            "https://"
        ):
            return invalid
        discovery_only = values.get("discovery_only") is True
        protected_discovery = discovery_only and directory == APP_AI_DIRECTORY
        if protected_discovery and not (
            _private_permissions(directory_metadata, 0o750)
            and _private_permissions(config_metadata, 0o440)
        ):
            return invalid
        files = {
            "ENERGY_AI_KEY_FILE": "runtime-production.key",
            "ENERGY_AI_CA_FILE": "ca.crt",
            "ENERGY_AI_CERT_FILE": "client.crt",
            "ENERGY_AI_CERT_KEY_FILE": "client.key",
        }
        for name in files.values():
            metadata = (directory / name).lstat()
            if not stat.S_ISREG(metadata.st_mode):
                return invalid
            if protected_discovery and not _private_permissions(metadata, 0o440):
                return invalid
        env = {
            "ENERGY_AI_ENABLED": "true",
            "ENERGY_AI_ENVIRONMENT": "production",
            "ENERGY_AI_BASE_URL": values["base_url"],
            "ENERGY_AI_STATUS_FILE": str(status_file),
            **{key: str(directory / name) for key, name in files.items()},
        }
        env["ENERGY_AI_DISCOVERY_ONLY"] = "true" if discovery_only else "false"
        AISettings.from_environment(env)
        return env
    except (OSError, ValueError, TypeError, RecursionError):
        # No exception text: paths or malformed config may contain credentials.
        return invalid
