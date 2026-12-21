"""In-memory HA service bus and simulated station. No network or device access."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from energy_optimizer.ev_audit import decision_log
from energy_optimizer.ev_ha_runtime import EVConnection
from energy_optimizer.ev_session import Feedback
from energy_optimizer.solar_headroom import VERSION

AT = datetime(2026, 12, 11, 20, 55, tzinfo=UTC)
SWITCH = "switch.ev_charger_lab_start_charging"
PHONE = "mobile_app_fixture"
POWER = "sensor.ev_charger_lab_charging_power"
OPTIONS = SimpleNamespace(
    ev_guard_enabled=True,
    ev_guard_charger_switch=SWITCH,
    ev_chart_charger_prefix="sensor.ev_charger_lab",
    ev_guard_notify_service=PHONE,
)


def offer():
    return dict(
        policy_version=VERSION,
        action="CHARGE_EV",
        created_at_utc=AT.isoformat(),
        next_interval_start_utc=AT.isoformat(),
        next_ev_ac_kwh=7 / 12,
        next_export_kwh=0,
        blockers=[],
        ready_by_utc=(AT + timedelta(minutes=5)).isoformat(),
        assumptions=dict(charger_kw=7, ev_only=True),
        ev_target_percent=100,
        ev_soc_percent=40,
    )


class Evidence:
    watched = {POWER}
    blocker = None

    def __init__(self, options):
        self.sample = None

    def update(self, state):
        self.sample = state.get("sample")

    def feedback(self, now):
        return self.sample

    def start_blocker(self, now, plan):
        return self.blocker

    def periodic_blocker(self, now, plan, *, until, pending):
        self.periodic_check = (now, until, pending)
        return self.blocker

    def running_blocker(self, now, plan):
        return self.blocker

    def confirmed_evidence(self, now, plan):
        return {
            "reported_at_utc": self.sample.reported_at,
            "ev_power_w": self.sample.power_w,
        }


class Bus:
    def __init__(self):
        self.calls = []
        self.handlers = {}
        self.fail = None
        self.sample = Feedback(AT, True, False, 0)
        self.power_device = "station"
        self.now = AT

    async def subscribe(self, name, callback):
        self.handlers[name] = callback

    def command(self, service, user="owner", target=SWITCH):
        self.handlers["call_service"](
            {
                "data": {
                    "domain": "switch",
                    "service": service,
                    "service_data": {"entity_id": [target]},
                },
                "context": {"user_id": user, "id": "request"},
            }
        )

    async def wait_closed(self):
        await self.disconnected.wait()

    async def station_snapshot(self, prefix):
        return [{"entity_id": POWER, "sample": self.sample}]

    async def request(self, kind, **data):
        if kind == "auth/current_user":
            return {"id": "app"}
        if kind == "get_config":
            return {"time_zone": "Australia/Brisbane"}
        if kind == "get_services":
            return {
                "switch": {"turn_on": {}, "turn_off": {}},
                "notify": {PHONE: {}},
                "persistent_notification": {"create": {}},
            }
        if kind == "config/entity_registry/list":
            return [
                {"entity_id": entity, "device_id": device, "platform": "sems"}
                for entity, device in ((SWITCH, "station"), (POWER, self.power_device))
            ]
        if kind == "config/device_registry/list":
            return [{"id": "station", "area_id": "garage", "labels": ["ev"]}]
        if kind == "config/area_registry/list":
            return [{"area_id": "garage", "floor_id": "ground", "labels": []}]
        if kind == "get_states":
            return [{"entity_id": POWER, "sample": self.sample}]
        assert kind == "call_service"
        self.calls.append(data)
        if data["domain"] == "switch":
            assert data["service_data"] == {"entity_id": SWITCH}
            self.command(data["service"], "app")
        if self.fail == data["service"]:
            raise RuntimeError("unconfirmed")
        return {"context": {"id": "request"}}

    @property
    def actions(self):
        return [entry["service"] for entry in self.calls]


def connection(tmp_path, bus):
    return EVConnection(
        OPTIONS, tmp_path / "state.json", bus, clock=lambda: bus.now, evidence=Evidence
    )


def test_shutdown_requests_one_stop_and_both_recovery_alerts(tmp_path):
    async def run():
        bus = Bus()
        owner = connection(tmp_path, bus)
        await owner.connect()
        owner.review(offer())
        owner.review(offer())
        await owner.drain()
        assert bus.actions == ["turn_on"]
        assert owner.guard.state.phase == "starting"
        await owner.close()
        assert bus.actions == ["turn_on", "turn_off", "create", PHONE]

    asyncio.run(run())


@pytest.mark.parametrize("verb", ["turn_off", "turn_on", "toggle"])
@pytest.mark.parametrize("before_send", [True, False])
def test_operator_wins_even_without_a_switch_change(tmp_path, verb, before_send):
    async def run():
        bus = Bus()
        owner = connection(tmp_path, bus)
        await owner.connect()
        owner.review(offer())
        if not before_send:
            await owner.drain()
        bus.command(verb)
        owner.review(offer())
        await owner.close()
        assert owner.guard.state.phase == "manual"
        assert bus.actions == ([] if before_send else ["turn_on"])
        another = connection(tmp_path, bus)
        await another.connect()
        another.review(offer())
        await another.close()
        assert bus.actions == ([] if before_send else ["turn_on"])

    asyncio.run(run())


def test_final_veto_before_dispatch_then_recheck_after_confirmation(tmp_path):
    path = tmp_path / "ev-decisions.jsonl"

    async def run():
        bus = Bus()
        owner = connection(tmp_path, bus)
        await owner.connect()
        owner.review(offer())
        owner.site.blocker = "site_power_limit"
        await owner.drain()
        assert owner.guard.state.phase == "idle"
        assert bus.calls == []
        veto = json.loads(path.read_text())
        assert veto["action"] == "WITHHELD"
        assert veto["blockers"] == ["site_power_limit"]
        assert SWITCH not in json.dumps(veto)
        owner.site.blocker = None
        bus.command("turn_on", target="switch.unrelated")
        owner.review(offer())
        await owner.drain()
        bus.now += timedelta(seconds=30)
        await owner.refresh()
        assert owner.site.periodic_check == (bus.now, AT + timedelta(minutes=5), True)
        bus.now += timedelta(seconds=50)
        bus.sample = Feedback(bus.now, True, True, 6600)
        await owner.refresh()
        assert owner.site.periodic_check == (bus.now, AT + timedelta(minutes=5), False)
        assert owner.guard.state.phase == "charging"
        owner.site.blocker = "battery_reserve_insufficient"
        await owner.refresh()
        await owner.close()
        assert bus.actions == ["turn_on", "turn_off", "create", PHONE]

    with decision_log(path):
        asyncio.run(run())
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["action"] for row in rows] == [
        "WITHHELD",
        "START_ACKNOWLEDGED",
        "STOP_ACKNOWLEDGED",
    ]
    assert SWITCH not in path.read_text()


@pytest.mark.parametrize("service", ["turn_on", "turn_off", "create", PHONE])
def test_uncertain_delivery_does_not_replay_switch_or_lose_alert(tmp_path, service):
    async def run():
        bus = Bus()
        bus.fail = service
        owner = connection(tmp_path, bus)
        await owner.connect()
        owner.review(offer())
        await owner.drain()
        owner.review(offer())
        await owner.close()
        assert bus.actions == ["turn_on", "turn_off", "create", PHONE]
        assert owner.guard.state.phase == "check"
        bus = Bus()
        restored = connection(tmp_path, bus)
        await restored.connect()
        restored.review(offer())
        await restored.close()
        assert bus.actions == ["create", PHONE]

    asyncio.run(run())


def test_unverified_device_pair_never_gets_control(tmp_path):
    async def run():
        bus = Bus()
        bus.power_device = "other"
        with pytest.raises(RuntimeError, match="station"):
            await connection(tmp_path, bus).connect()
        assert not bus.actions

    asyncio.run(run())


def test_conflicting_control_while_waiting_for_power_stops_immediately(tmp_path):
    async def run():
        bus = Bus()
        owner = connection(tmp_path, bus)
        await owner.connect()
        owner.review(offer())
        await owner.drain()
        bus.now += timedelta(seconds=40)
        await owner.refresh()
        assert bus.actions == ["turn_on"]
        owner.site.blocker = "site_control_conflict"
        await owner.refresh()
        await owner.drain()
        assert bus.actions == ["turn_on", "turn_off", "create", PHONE]
        await owner.close()

    asyncio.run(run())


def test_unattributed_start_loses_ownership_and_warns_the_operator(tmp_path):
    async def run():
        bus = Bus()
        owner = connection(tmp_path, bus)
        await owner.connect()
        send = bus.command
        bus.command = lambda service, user: send(service, user=None)
        owner.review(offer())
        await owner.drain()
        assert owner.guard.state.phase == "manual"
        assert bus.actions == ["turn_on", "create", PHONE]
        await owner.close()

    asyncio.run(run())


def test_clock_cutoff_stops_even_without_further_evidence(tmp_path):
    async def run():
        bus = Bus()
        owner = connection(tmp_path, bus)
        await owner.connect()
        owner.review(offer())
        await owner.drain()
        bus.now += timedelta(seconds=75)
        bus.sample = Feedback(bus.now, True, True, 6600)
        await owner.refresh()
        bus.now = AT + timedelta(minutes=5)
        await asyncio.sleep(0)
        await owner.drain()
        assert bus.actions == ["turn_on", "turn_off"]
        bus.now += timedelta(seconds=65)
        bus.sample = Feedback(bus.now, True, False, 0)
        await owner.refresh()
        await owner.close()
        assert owner.guard.state.phase == "idle"
        assert len(bus.actions) == 2

    asyncio.run(run())


def test_corrupt_checkpoint_alerts_but_cannot_start(tmp_path):
    async def run():
        bus = Bus()
        (tmp_path / "state.json.next").write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError):
            await connection(tmp_path, bus).connect()
        assert bus.actions == ["create", PHONE]

    asyncio.run(run())


def test_read_only_verifier_cannot_create_a_session(monkeypatch):
    from energy_optimizer import ev_ha_runtime as runtime

    monkeypatch.setattr(runtime, "SiteEvidence", Evidence)
    bus = Bus()
    asyncio.run(runtime._verify(OPTIONS, bus))
    assert bus.calls == []
    assert set(bus.handlers) == {"call_service", "state_changed"}


@pytest.mark.parametrize(
    ("minutes_before_seven", "required"),
    [(182, False), (181, True), (180, True), (1, True), (0, False)],
)
def test_station_refresh_starts_one_minute_before_the_first_ev_review(
    minutes_before_seven, required
):
    from energy_optimizer.ev_ha_runtime import _station_refresh_window

    now = AT + timedelta(minutes=5 - minutes_before_seven)
    assert _station_refresh_window(now) is required


def test_live_host_survives_idle_wait_and_releases_socket_on_disconnect(tmp_path):
    from energy_optimizer.ev_ha_runtime import EVGuardHost

    async def run():
        bus = Bus()
        bus.disconnected = asyncio.Event()
        owner = connection(tmp_path, bus)
        await owner.connect()
        host = EVGuardHost(options=OPTIONS, token="", checkpoint=owner.checkpoint)
        host._loop = asyncio.get_running_loop()
        task = asyncio.create_task(host._watch(owner))
        try:
            await asyncio.sleep(1.15)
            if task.done():
                task.result()
                pytest.fail("Stopped while the station was still connected")
            assert host._connection is owner
            bus.disconnected.set()
            await asyncio.wait_for(task, timeout=2)
            assert bus.actions == []
        finally:
            await owner.close()

    asyncio.run(run())


def test_unrelated_area_commands_cannot_cancel_an_owned_stop(tmp_path):
    async def run():
        bus = Bus()
        owner = connection(tmp_path, bus)
        await owner.connect()
        owner.review(offer())
        await owner.drain()
        for group in ("area_id", "label_id", "floor_id", "device_id"):
            bus.handlers["call_service"](
                {
                    "data": {
                        "domain": "homeassistant",
                        "service": "turn_on",
                        "service_data": {group: ["unrelated"]},
                    },
                    "context": {"user_id": "owner"},
                }
            )
        bus.handlers["call_service"](
            {
                "data": {"domain": "switch", "service": "toggle", "service_data": {}},
            }
        )
        assert owner.guard.state.phase == "starting"
        await owner.close()
        assert bus.actions[:2] == ["turn_on", "turn_off"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("field", "target"),
    [
        ("device_id", "station"),
        ("area_id", "garage"),
        ("floor_id", "ground"),
        ("label_id", "ev"),
        ("entity_id", "all"),
    ],
)
def test_station_group_handoff_warns_and_relinquishes(tmp_path, field, target):
    async def run():
        bus = Bus()
        owner = connection(tmp_path, bus)
        await owner.connect()
        owner.review(offer())
        await owner.drain()
        bus.handlers["call_service"](
            {
                "data": {
                    "domain": "switch",
                    "service": "turn_on",
                    "service_data": {field: [target]},
                },
                "context": {"user_id": "owner"},
            }
        )
        assert owner.guard.state.phase == "manual"
        await owner.close()
        assert bus.actions == ["turn_on", "create", PHONE]

    asyncio.run(run())


@pytest.mark.parametrize("veto", [None, "charger_feedback_invalid", "site_power_limit"])
def test_delayed_confirmation_triggers_new_evaluation_once_per_block(tmp_path, veto):
    async def run():
        bus = Bus()
        begin = AT - timedelta(minutes=5)
        bus.now = begin
        bus.sample = Feedback(begin, True, False, 0)
        checks = []

        def renew(now, evidence):
            checks.append(evidence["ev_power_w"])
            return {
                **offer(),
                "created_at_utc": now.isoformat(),
                "confirmed_ev_only": True,
            }

        owner = EVConnection(
            OPTIONS,
            tmp_path / "state.json",
            bus,
            clock=lambda: bus.now,
            evidence=Evidence,
            confirmed_review=renew,
        )
        await owner.connect()
        first = {
            **offer(),
            "created_at_utc": begin.isoformat(),
            "next_interval_start_utc": begin.isoformat(),
        }
        owner.review({**first, "confirmed_ev_only": True})
        assert owner.guard.state.phase == "idle"
        owner.review(first)
        await owner.drain()
        bus.now = begin + timedelta(seconds=20)
        owner.review({})
        bus.now = begin + timedelta(seconds=90)
        bus.sample = Feedback(bus.now, True, True, 6600)
        await owner.refresh()
        bus.now = AT - timedelta(seconds=30)
        bus.sample = Feedback(bus.now, True, True, 6570)
        await owner.refresh()
        assert checks == [6600]
        owner.site.blocker = veto
        bus.now = AT
        owner.guard._expire(owner.guard.state)
        await owner.drain()
        if veto:
            assert owner.guard.state.phase == "stopping"
            assert bus.actions == ["turn_on", "turn_off"]
        else:
            assert owner.guard.state.until == AT + timedelta(minutes=5)
            assert bus.actions == ["turn_on"]
        await owner.close()

    asyncio.run(run())
