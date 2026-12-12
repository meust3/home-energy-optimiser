"""Single-session, no-retry WebSocket transport for the Supervisor Core proxy."""

import asyncio
import json
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Self

from websockets.asyncio.client import ClientConnection, connect

from energy_optimizer import entity_ids

_DEADLINE = 8
_LOG = logging.getLogger(__name__)
_EventHandler = Callable[[dict[str, Any]], None]
_STATION_TEMPLATE = """\
{% set ns = namespace(rows=[]) %}
{% for entity in entities %}
  {% set s = states[entity] %}
  {% set ns.rows = ns.rows + [[s.entity_id, s.state,
      s.attributes.get('unit_of_measurement'), as_timestamp(s.last_reported)]] %}
{% endfor %}
{{ ns.rows | to_json }}"""


def _station_rows(event: object, entities: list[str]) -> list[dict]:
    try:
        if not isinstance(event, dict) or "error" in event:
            raise ValueError
        rows = event["result"]
        if isinstance(rows, str):
            rows = json.loads(rows)
        if not isinstance(rows, list) or len(rows) != len(entities):
            raise ValueError
        snapshot = []
        for expected, row in zip(entities, rows, strict=True):
            entity, value, unit, stamp = row
            if (
                entity != expected
                or not isinstance(value, str)
                or (unit is not None and not isinstance(unit, str))
                or type(stamp) not in (float, int)
            ):
                raise ValueError
            snapshot.append(
                {
                    "entity_id": expected,
                    "state": value,
                    "attributes": {"unit_of_measurement": unit},
                    "last_reported": datetime.fromtimestamp(stamp, UTC).isoformat(),
                }
            )
        return snapshot
    except (KeyError, ValueError, TypeError, OverflowError, OSError, RecursionError):
        raise RuntimeError("Invalid Core station snapshot") from None


class _CoreConnection(connect):
    """Never follow a redirect away from the fixed Supervisor destination."""

    def process_redirect(self, exc: Exception) -> Exception:
        return exc


class CoreSocket:
    """Authenticate once and route replies and subscriptions by monotone IDs."""

    def __init__(self, token: str):
        if not isinstance(token, str) or not token.strip():
            raise RuntimeError("Missing Supervisor authentication")
        self._token = token
        self._ws: ClientConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._closed = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._last_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._renders: dict[int, asyncio.Future] = {}
        self._subscriptions: dict[int, tuple[str, _EventHandler]] = {}

    async def __aenter__(self) -> Self:
        if not self._token:
            raise RuntimeError("Core session already used")
        token, self._token = self._token, ""
        # Protocol debug logging would expose both auth frames and household data.
        silent = logging.Logger("ev.core.protocol")
        silent.disabled = True
        try:
            async with asyncio.timeout(_DEADLINE):
                self._ws = await _CoreConnection(
                    "ws://supervisor/core/websocket",
                    proxy=None,
                    open_timeout=_DEADLINE,
                    close_timeout=2,
                    max_size=8 * 1024 * 1024,
                    logger=silent,
                )
                if json.loads(await self._ws.recv()).get("type") != "auth_required":
                    raise RuntimeError("Unexpected Core greeting")
                await self._ws.send(json.dumps({"type": "auth", "access_token": token}))
                if json.loads(await self._ws.recv()).get("type") != "auth_ok":
                    raise RuntimeError("Core authentication rejected")
        except asyncio.CancelledError:
            await self._close()
            raise
        except Exception:
            await self._close()
            raise RuntimeError("Core connection or authentication failed") from None
        self._reader = asyncio.create_task(self._receive(self._ws))
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._reader is not None:
            self._reader.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader
        await self._close()

    async def wait_closed(self) -> None:
        await self._closed.wait()

    async def _close(self) -> None:
        self._closed.set()
        for future in (*self._pending.values(), *self._renders.values()):
            if not future.done():
                future.set_result(None)
        self._pending.clear()
        self._renders.clear()
        self._subscriptions.clear()
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                async with asyncio.timeout(2):
                    await ws.close()
            except Exception:
                _LOG.warning("Core socket close failed")

    async def _receive(self, ws: ClientConnection) -> None:
        try:
            while True:
                message = json.loads(await ws.recv())
                key = message["id"]
                if type(key) is not int:
                    raise ValueError("Invalid message ID")
                if message["type"] == "event":
                    if key in self._renders:
                        rendered = self._renders[key]
                        if not rendered.done():
                            rendered.set_result(message["event"])
                    elif key in self._subscriptions:
                        expected, callback = self._subscriptions[key]
                        event = message["event"]
                        if event["event_type"] != expected:
                            raise ValueError("Unexpected event type")
                        callback(event)
                elif message["type"] == "result":
                    future = self._pending.get(key)
                    if future is not None and not future.done():
                        future.set_result(message)
                else:
                    raise ValueError("Unexpected Core message")
        except Exception:
            # A missed event could hide a manual override. Stop this session.
            _LOG.warning("Core event stream interrupted")
        finally:
            await self._close()

    async def request(self, kind: str, **data: Any) -> Any:
        if not kind or kind == "render_template" or "id" in data or "type" in data:
            raise RuntimeError("Invalid Core request")
        return await self._exchange(kind, data)

    async def station_snapshot(self, prefix: str) -> list[dict]:
        """Read the four charger signals and both site power reports independently."""
        if not isinstance(prefix, str) or not re.fullmatch(
            r"sensor\.ev_charger_[a-z0-9_]{1,200}", prefix
        ):
            raise RuntimeError("Invalid Core station prefix")
        entities = [
            f"{prefix}_charging_power",
            f"{prefix}_status",
            f"{prefix}_plug",
            f"switch.{prefix.removeprefix('sensor.')}_start_charging",
            entity_ids.GOODWE_PV_POWER,
            entity_ids.GOODWE_HOUSE_CONSUMPTION,
        ]
        payload = {"template": _STATION_TEMPLATE, "variables": {"entities": entities}}
        rendered = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(_DEADLINE):
                # Reserve time for unsubscribe even if the first event never arrives.
                cutoff = asyncio.get_running_loop().time() + _DEADLINE * 0.75
                key = await self._exchange("render_template", payload, render=rendered)
                try:
                    async with asyncio.timeout_at(cutoff):
                        event = await rendered
                except TimeoutError:
                    event = None
                self._renders.pop(key, None)
                await self.request("unsubscribe_events", subscription=key)
        except asyncio.CancelledError:
            await self._close()
            raise
        except Exception:
            # Lost ACKs leave subscription ownership uncertain. End the session.
            await self._close()
            raise RuntimeError("Core station snapshot unconfirmed") from None
        return _station_rows(event, entities)

    async def subscribe(self, event_type: str, callback: _EventHandler) -> None:
        if event_type not in ("call_service", "state_changed") or not callable(
            callback
        ):
            raise RuntimeError("Invalid Core subscription")
        await self._exchange("subscribe_events", {"event_type": event_type}, callback)

    async def _exchange(
        self,
        kind: str,
        data: dict[str, Any],
        callback: _EventHandler | None = None,
        *,
        render: asyncio.Future | None = None,
    ) -> Any:
        key = 0
        accepted = False
        try:
            async with asyncio.timeout(_DEADLINE):
                async with self._send_lock:
                    if self._ws is None or self._reader is None:
                        raise RuntimeError("Core session unavailable")
                    self._last_id += 1
                    key = self._last_id
                    future = asyncio.get_running_loop().create_future()
                    self._pending[key] = future
                    if callback is not None:
                        self._subscriptions[key] = (data["event_type"], callback)
                    if render is not None:
                        self._renders[key] = render
                    await self._ws.send(
                        json.dumps({"type": kind, "id": key, **data}, allow_nan=False)
                    )
                reply = await future
                if reply is None or reply.get("success") is not True:
                    raise RuntimeError("Core request unconfirmed")
                accepted = True
                return key if render is not None else reply.get("result")
        except Exception:
            raise RuntimeError("Core request failed or unconfirmed") from None
        finally:
            self._pending.pop(key, None)
            if not accepted:
                self._subscriptions.pop(key, None)
                self._renders.pop(key, None)
