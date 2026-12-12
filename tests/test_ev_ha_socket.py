"""Offline WebSocket protocol tests. No Home Assistant or device connections."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from energy_optimizer import entity_ids
from energy_optimizer import ev_ha_socket as transport

TOKEN = "synthetic-server-marker"


class Peer:
    def __init__(self):
        self.received = asyncio.Queue()
        self.sent = asyncio.Queue()
        self.closed = False
        self.feed(type="auth_required")
        self.feed(type="auth_ok")

    def feed(self, **message):
        self.received.put_nowait(json.dumps(message))

    async def recv(self):
        item = await self.received.get()
        if item is None:
            raise OSError(TOKEN)
        return item

    async def send(self, message):
        self.sent.put_nowait(json.loads(message))

    async def close(self):
        self.closed = True


@pytest.fixture
def peer(monkeypatch):
    remote = Peer()
    connect = AsyncMock(return_value=remote)
    monkeypatch.setattr(transport, "_CoreConnection", connect)
    return remote, connect


def test_fixed_route_and_concurrent_responses_with_interleaved_events(peer):
    remote, connect = peer

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            assert connect.call_args.args == ("ws://supervisor/core/websocket",)
            options = connect.call_args.kwargs
            assert options["proxy"] is None
            assert not options["logger"].isEnabledFor(10)
            assert remote.sent.get_nowait() == {"type": "auth", "access_token": TOKEN}
            events = []
            for event in ("state_changed", "call_service"):
                task = asyncio.create_task(client.subscribe(event, events.append))
                sent = await remote.sent.get()
                assert sent["type"] == "subscribe_events"
                assert sent["event_type"] == event
                remote.feed(id=sent["id"], type="result", success=True, result=None)
                remote.feed(id=sent["id"], type="event", event={"event_type": event})
                await task
            a = asyncio.create_task(client.request("get_states"))
            b = asyncio.create_task(client.request("get_config"))
            assert await remote.sent.get() == {"id": 3, "type": "get_states"}
            assert await remote.sent.get() == {"id": 4, "type": "get_config"}
            remote.feed(id=4, type="result", success=True, result={})
            remote.feed(id=2, type="event", event={"event_type": "call_service"})
            remote.feed(id=3, type="result", success=True, result=[])
            assert await asyncio.gather(a, b) == [[], {}]
            assert events == [
                {"event_type": "state_changed"},
                {"event_type": "call_service"},
                {"event_type": "call_service"},
            ]
        assert remote.closed
        await client.wait_closed()

    asyncio.run(asyncio.wait_for(scenario(), 2))


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "wrong_entity",
        "no_clock",
        "no_pv_clock",
        "no_house_clock",
        "error",
        "timeout",
        "unsubscribe",
    ],
)
def test_station_snapshot_fails_closed_without_fallback(
    peer, monkeypatch, fault, caplog
):
    remote, _ = peer

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            await remote.sent.get()
            if fault == "timeout":
                monkeypatch.setattr(transport, "_DEADLINE", 0.30)
            task = asyncio.create_task(client.station_snapshot(_STATION))
            start = await remote.sent.get()
            remote.feed(id=start["id"], type="result", success=True)
            rows = [[entity, "0", None, 1700000000] for entity in _SIGNALS]
            if fault == "missing":
                rows.pop()
            elif fault == "wrong_entity":
                rows[0][0] = "sensor.other"
            elif fault == "no_clock":
                rows[0][-1] = None
            elif fault == "no_pv_clock":
                rows[4][-1] = None
            elif fault == "no_house_clock":
                rows[5][-1] = None
            if fault == "error":
                remote.feed(id=start["id"], type="event", event={"error": TOKEN})
            elif fault != "timeout":
                remote.feed(id=start["id"], type="event", event={"result": rows})
            end = await remote.sent.get()
            assert end["type"] == "unsubscribe_events"
            assert end["subscription"] == start["id"]
            remote.feed(
                id=end["id"], type="result", success=fault != "unsubscribe", error=TOKEN
            )
            with pytest.raises(RuntimeError) as error:
                await task
            assert TOKEN not in str(error.value) + caplog.text
            assert remote.sent.empty()
            assert remote.closed == (fault == "unsubscribe")

    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_disconnect_after_render_ack_fails_snapshot_promptly(peer):
    remote, _ = peer

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            await remote.sent.get()
            task = asyncio.create_task(client.station_snapshot(_STATION))
            start = await remote.sent.get()
            remote.feed(id=start["id"], type="result", success=True)
            remote.received.put_nowait(None)
            with pytest.raises(RuntimeError):
                await task
            await client.wait_closed()
            assert remote.closed
            assert remote.sent.empty()

    asyncio.run(asyncio.wait_for(scenario(), 2))


_STATION = "sensor.ev_charger_example_2"
_SIGNALS = [
    _STATION + "_charging_power",
    _STATION + "_status",
    _STATION + "_plug",
    "switch.ev_charger_example_2_start_charging",
    entity_ids.GOODWE_PV_POWER,
    entity_ids.GOODWE_HOUSE_CONSUMPTION,
]


@pytest.mark.parametrize("encoded", [True, False])
def test_station_snapshot_accepts_first_event_only_and_unsubscribes(peer, encoded):
    from datetime import UTC, datetime

    remote, _ = peer

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            await remote.sent.get()
            task = asyncio.create_task(client.station_snapshot(_STATION))
            sent = await remote.sent.get()
            assert sent["type"] == "render_template"
            assert sent["variables"] == {"entities": _SIGNALS}
            assert _STATION not in sent["template"]
            assert ".last_reported" in sent["template"]
            assert "last_updated" not in sent["template"]
            # Identical zero EV and overnight PV values retain distinct report times.
            values = ["0", "available", "connected", "off", "0", "710"]
            rows = [
                [entity, values[i], "W" if i in (0, 4, 5) else None, 1700000000 + i]
                for i, entity in enumerate(_SIGNALS)
            ]
            result = json.dumps(rows) if encoded else rows
            ack = {"id": sent["id"], "type": "result", "success": True}
            if encoded:
                remote.feed(**ack)
            remote.feed(id=sent["id"], type="event", event={"result": result})
            remote.feed(id=sent["id"], type="event", event={"result": TOKEN})
            if not encoded:
                remote.feed(**ack)
            end = await remote.sent.get()
            assert end == {
                "type": "unsubscribe_events",
                "id": sent["id"] + 1,
                "subscription": sent["id"],
            }
            assert not task.done()
            remote.feed(id=end["id"], type="result", success=True)
            assert await task == [
                {
                    "entity_id": entity,
                    "state": value,
                    "attributes": {"unit_of_measurement": unit},
                    "last_reported": datetime.fromtimestamp(stamp, UTC).isoformat(),
                }
                for entity, value, unit, stamp in rows
            ]

    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_station_snapshot_rejects_injection_without_submitting(peer):
    remote, _ = peer

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            await remote.sent.get()
            for prefix in ("sensor.ev_charger_", _STATION + "{{ 0 }}", "sensor.other"):
                with pytest.raises(RuntimeError):
                    await client.station_snapshot(prefix)
            with pytest.raises(RuntimeError):
                await client.request("render_template", template=TOKEN)
            assert remote.sent.empty()

    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_reject_http_redirect_before_auth():
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    response = Response(302, "Redirect", Headers(Location="/untrusted"))
    error = InvalidStatus(response)
    connection = transport._CoreConnection("ws://supervisor/core/websocket", proxy=None)
    assert connection.process_redirect(error) is error


@pytest.mark.parametrize("greeting", ["wrong_server", "auth_required"])
def test_failed_auth_redacts_and_closes(peer, greeting, caplog):
    remote, connect = peer
    remote.received = asyncio.Queue()
    remote.feed(type=greeting)
    remote.feed(type="auth_invalid", message=TOKEN)

    async def scenario():
        with pytest.raises(RuntimeError) as error:
            async with transport.CoreSocket(TOKEN):
                pytest.fail("Unexpected authentication success")
        assert TOKEN not in str(error.value) + caplog.text
        assert remote.sent.qsize() == int(greeting == "auth_required")
        assert remote.closed
        connect.assert_awaited_once()

    asyncio.run(scenario())


def test_pending_requests_fail_on_disconnect_without_replay(peer, caplog):
    remote, connect = peer

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            await remote.sent.get()
            pending = [
                asyncio.create_task(client.request("get_states")) for _ in range(2)
            ]
            for _ in pending:
                await remote.sent.get()
            remote.received.put_nowait(None)
            await client.wait_closed()
            for task in [*pending, client.request("get_config")]:
                with pytest.raises(RuntimeError) as error:
                    await task
                assert TOKEN not in str(error.value) + caplog.text
            assert remote.sent.empty()
        assert remote.closed
        connect.assert_awaited_once()

    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_reject_reserved_keys_and_redact_service_error(peer, caplog):
    remote, _ = peer

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            await remote.sent.get()
            for fields in ({"id": 9}, {"type": "other"}):
                with pytest.raises(RuntimeError):
                    await client.request("test", **fields)
            with pytest.raises(RuntimeError):
                await client.subscribe("other", lambda _: None)
            assert remote.sent.empty()
            task = asyncio.create_task(client.request("test"))
            command = await remote.sent.get()
            remote.feed(id=command["id"], type="result", success=False, error=TOKEN)
            with pytest.raises(RuntimeError) as error:
                await task
            assert TOKEN not in str(error.value) + caplog.text

    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_timeout_ignores_late_reply_and_never_replays(peer, monkeypatch):
    remote, _ = peer

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            await remote.sent.get()
            monkeypatch.setattr(transport, "_DEADLINE", 0.01)
            with pytest.raises(RuntimeError):
                await client.request("test")
            sent = await remote.sent.get()
            assert remote.sent.empty()
            remote.feed(id=sent["id"], type="result", success=True, result="stale")
            monkeypatch.setattr(transport, "_DEADLINE", 1)
            task = asyncio.create_task(client.request("get_config"))
            new = await remote.sent.get()
            assert new["id"] > sent["id"]
            remote.feed(id=new["id"], type="result", success=True, result="new")
            assert await task == "new"

    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_callback_failure_stops_session_without_exposing_event(peer, caplog):
    remote, _ = peer

    def fail(event):
        raise RuntimeError(event)

    async def scenario():
        async with transport.CoreSocket(TOKEN) as client:
            await remote.sent.get()
            task = asyncio.create_task(client.subscribe("call_service", fail))
            sent = await remote.sent.get()
            remote.feed(id=sent["id"], type="result", success=True)
            await task
            event = {"event_type": "call_service", "data": TOKEN}
            remote.feed(id=sent["id"], type="event", event=event)
            await client.wait_closed()
            assert TOKEN not in caplog.text
            assert remote.closed

    asyncio.run(asyncio.wait_for(scenario(), 2))
