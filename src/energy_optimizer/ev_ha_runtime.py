"""Opt-in EV control. One socket, one session owner, no database or export path."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING

from energy_optimizer.ev_audit import log_review
from energy_optimizer.ev_ha_site import SiteEvidence
from energy_optimizer.ev_ha_socket import CoreSocket
from energy_optimizer.ev_session import LOCAL, SessionEvent, open_session

if TYPE_CHECKING:
    from energy_optimizer.home_assistant_app import HomeAssistantAppOptions

_LOG = logging.getLogger(__name__)
_CHECK_ID = "home_energy_ev_guard"
_ACTIVE = ("starting", "charging", "stopping")


def _utc() -> datetime:
    return datetime.now(UTC)


def _station_refresh_window(now: datetime) -> bool:
    """Refresh idle station evidence one minute before 04:00 Brisbane."""
    return time(3, 59) <= now.astimezone(LOCAL).time() < time(7)


def _targets(data: dict, name: str) -> list[str]:
    value = data.get(name, [])
    if isinstance(value, str):
        return [item.strip() for item in value.split(",")]
    return value if isinstance(value, list) else []


async def _identity(
    socket: CoreSocket, switch: str, power: str, phone: str
) -> tuple[str, dict[str, set[str]]]:
    user = await socket.request("auth/current_user")
    config = await socket.request("get_config")
    services = await socket.request("get_services")
    operator = user["id"]
    if not operator or config["time_zone"] != LOCAL.key:
        raise RuntimeError("Unverified EV host")
    for domain, name in (
        ("switch", "turn_on"),
        ("switch", "turn_off"),
        ("notify", phone),
        ("persistent_notification", "create"),
    ):
        if name not in services.get(domain, {}):
            raise RuntimeError("Missing EV service")
    entities = await socket.request("config/entity_registry/list")
    pair = {
        entry["entity_id"]: entry.get("device_id")
        for entry in entities
        if entry["entity_id"] in (switch, power)
        and entry.get("platform") == "sems"
        and not entry.get("disabled_by")
    }
    device = pair.get(switch)
    if not device or device != pair.get(power):
        raise RuntimeError("Unverified SEMS station")
    # A command for a different room must never disarm our stop timer.
    entry = next(e for e in entities if e["entity_id"] == switch)
    devices = await socket.request("config/device_registry/list")
    station = next((d for d in devices if d["id"] == device), None)
    if not station:
        raise RuntimeError("Missing SEMS device")
    area_id = entry.get("area_id") or station.get("area_id")
    areas = await socket.request("config/area_registry/list")
    area = next((a for a in areas if a.get("area_id") == area_id), {})
    labels = {
        label for item in (entry, station, area) for label in item.get("labels") or []
    }
    return operator, {
        "device_id": {device},
        "area_id": {area_id} if area_id else set(),
        "floor_id": {area["floor_id"]} if area.get("floor_id") else set(),
        "label_id": labels,
    }


async def _verify(options: HomeAssistantAppOptions, socket: CoreSocket) -> None:
    prefix = options.ev_chart_charger_prefix
    await _identity(
        socket,
        options.ev_guard_charger_switch,
        prefix + "_charging_power",
        options.ev_guard_notify_service,
    )
    await socket.subscribe("call_service", lambda _: None)
    await socket.subscribe("state_changed", lambda _: None)
    rows = await socket.station_snapshot(prefix)
    site = SiteEvidence(options)
    for row in rows:
        site.update(row)
    _LOG.info(
        "EV wiring verified with starts disabled. Fresh station feedback=%s",
        site.feedback(_utc()) is not None,
    )


def verify_disabled_guard(options: HomeAssistantAppOptions, token: str) -> None:
    """Single read-only commissioning check. No owner or service calls."""

    async def check() -> None:
        async with CoreSocket(token) as socket:
            await _verify(options, socket)

    try:
        asyncio.run(check())
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, OverflowError):
        _LOG.error("EV wiring verification failed. Starts remain disabled")


class EVConnection:
    """All state transitions and command submissions run on the socket loop."""

    def __init__(
        self,
        options: HomeAssistantAppOptions,
        checkpoint: Path,
        socket: CoreSocket,
        *,
        clock: Callable[[], datetime] = _utc,
        evidence: Callable = SiteEvidence,
        confirmed_review: Callable[[datetime, dict], dict] | None = None,
        delivered: set[tuple[str, str]] | None = None,
    ):
        if options.ev_guard_enabled is not True:
            raise ValueError("EV control is disabled")
        self.socket, self.clock = socket, clock
        self.checkpoint = checkpoint
        self.switch = options.ev_guard_charger_switch
        self.prefix = options.ev_chart_charger_prefix
        self.power = options.ev_chart_charger_prefix + "_charging_power"
        self.phone = options.ev_guard_notify_service
        self.site = evidence(options)
        self.tasks: set[asyncio.Task] = set()
        self.plan: dict = {}
        self.ready = False
        self.operator = ""
        self.groups: dict[str, set[str]] = {}
        self.pending: dict[str, str | None] = {}
        self.changed: set[str] | None = None
        self.latest = None
        self._confirmed_review = confirmed_review
        self._assessed = None
        self._delivered = delivered if delivered is not None else set()

    async def connect(self) -> None:
        self.operator, self.groups = await _identity(
            self.socket, self.switch, self.power, self.phone
        )
        try:
            self.guard = open_session(
                self.checkpoint,
                clock=self.clock,
                emit=self._emit,
                can_renew=lambda now: (
                    self.ready and self.site.running_blocker(now, self.plan) is None
                ),
            )
        except (ValueError, OSError, TypeError, OverflowError):
            await self._alert("checkpoint_unreadable")
            raise
        await self.socket.subscribe("call_service", self._command)
        await self.socket.subscribe("state_changed", self._state)
        self.ready = True
        await self.refresh()

    def _command(self, event: dict) -> None:
        data = event["data"]
        service = data["service"]
        if data["domain"] not in {"switch", "homeassistant"} or service not in {
            "turn_on",
            "turn_off",
            "toggle",
        }:
            return
        target = data["service_data"]
        entities = _targets(target, "entity_id")
        broad = "all" in entities or any(
            value in targets
            for name, targets in self.groups.items()
            for value in _targets(target, name)
        )
        if self.switch not in entities and not broad:
            return
        context = event.get("context") or {}
        if (
            data["domain"] == "switch"
            and service in self.pending
            and self.pending[service] is None
            and entities == [self.switch]
            and not broad
            and context.get("user_id") == self.operator
            and context.get("id")
        ):
            # A service event can arrive before its acknowledgement. Claim
            # only one matching event and verify its context on return.
            self.pending[service] = context["id"]
            return
        state = self.guard.state
        self.guard.manual_override()
        if broad and state.phase in _ACTIVE:
            self._emit(
                SessionEvent(
                    self.clock(),
                    state.session_id,
                    "CHECK",
                    "group command took over charging",
                )
            )

    def _state(self, event: dict) -> None:
        data = event["data"]
        entity = data["entity_id"]
        if entity not in self.site.watched:
            return
        if self.changed is not None:
            self.changed.add(entity)
        self.site.update(data.get("new_state") or {"entity_id": entity})
        self._observe()

    def _observe(self) -> None:
        sample = self.site.feedback(self.clock())
        self.latest = sample
        if sample is not None:
            self.guard.observe(sample)

    async def refresh(self) -> None:
        """Refresh unchanged reports without treating a read as a new report."""
        self.changed = set()
        states = await self.socket.request("get_states")
        watched = self.site.watched
        snapshot = {s["entity_id"]: s for s in states if s["entity_id"] in watched}
        del states
        for row in await self.socket.station_snapshot(self.prefix):
            snapshot[row["entity_id"]] = row
        for entity in watched - self.changed:
            self.site.update(snapshot.get(entity, {"entity_id": entity}))
        self.changed = None
        self._observe()
        state = self.guard.state
        if state.phase in {"starting", "charging"}:
            reason = self.site.periodic_blocker(
                self.clock(),
                self.plan,
                until=state.until,
                pending=state.phase == "starting",
            )
            if reason:
                self.guard.safety_stop(reason)
            elif state.phase == "charging":
                await self._reassess()

    async def _reassess(self) -> None:
        """After the first confirmed draw, re-evaluate the open interval once."""
        state = self.guard.state
        if self._confirmed_review is None or self._assessed == (
            state.session_id,
            state.until,
        ):
            return
        now = self.clock()
        if now >= state.until or state.until.astimezone(LOCAL).hour >= 7:
            return
        evidence = self.site.confirmed_evidence(now, self.plan)
        if not evidence or evidence["reported_at_utc"] <= state.until - timedelta(
            minutes=5
        ):
            return
        # Wait for the current collector and linked forecast to be available.
        if now < state.until - timedelta(minutes=4):
            return
        self._assessed = (state.session_id, state.until)
        result = await asyncio.to_thread(self._confirmed_review, now, evidence)
        if self.ready and self.guard.state is state:
            if result.get("confirmed_ev_only") is True:
                self.review(result)
            else:
                self.guard.review({})

    def review(self, plan: dict) -> None:
        if not self.ready:
            return
        self._observe()
        if self.guard.state.phase == "starting":
            return
        if self.guard.state.phase == "charging" and self.site.running_blocker(
            self.clock(), plan
        ):
            self.guard.review({})
            return
        if self.guard.state.phase in ("idle", "manual"):
            self.plan = plan
        elif self.guard.state.phase == "charging" and plan.get("action") == "CHARGE_EV":
            self.plan = {
                **plan,
                "reserve_kwh": max(
                    self.plan.get("reserve_kwh", 0), plan.get("reserve_kwh", 0)
                ),
            }
        self.guard.review(plan)

    def _emit(self, event: SessionEvent) -> None:
        task = asyncio.create_task(self._dispatch(event))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _dispatch(self, event: SessionEvent) -> None:
        if event.action == "CHECK":
            await self._alert(event.reason, event.session_id)
            return
        state = self.guard.state
        if state.session_id != event.session_id or not state.session_id:
            return
        provenance = self.plan.get("provenance")
        parent = (
            provenance.get("source_decision_run_id")
            if isinstance(provenance, dict)
            else None
        )
        if event.action == "START":
            if state.phase != "starting" or not self.ready:
                return
            now = self.clock()
            veto = (
                self.site.start_blocker(now, self.plan)
                if timedelta(0) <= now - event.at <= timedelta(seconds=5)
                else "start_expired"
            )
            if veto:
                self.guard.cancel_unsent_start()
                await asyncio.to_thread(
                    log_review,
                    "guard",
                    now,
                    parent,
                    {"action": "WITHHELD", "blockers": [veto]},
                )
                return
            service = "turn_on"
        elif event.action == "STOP" and state.phase in {"stopping", "check"}:
            service = "turn_off"
        else:
            return
        self.pending[service] = None
        try:
            reply = await self.socket.request(
                "call_service",
                domain="switch",
                service=service,
                service_data={"entity_id": self.switch},
            )
            context = (reply or {}).get("context") or {}
            if not context.get("id") or context["id"] != self.pending[service]:
                raise RuntimeError("EV ownership not confirmed")
        except (RuntimeError, AttributeError, TypeError):
            _LOG.error("EV switch request unconfirmed")
            outcome = "UNCONFIRMED"
            if self.guard.state.session_id == event.session_id:
                self.guard.communication_lost()
            else:
                await self._alert("uncertain handover", event.session_id)
        else:
            outcome = "ACKNOWLEDGED"
        finally:
            self.pending.pop(service, None)
        # Log only after handling ownership and releasing the pending request.
        await asyncio.to_thread(
            log_review,
            "guard",
            self.clock(),
            parent,
            {"action": f"{event.action}_{outcome}"},
        )

    async def _alert(self, reason: str, session_id: str = "") -> None:
        message = (
            "Check the car now. Stop charging locally if needed. "
            f"Automatic EV charging is suspended ({reason.replace('_', ' ')})."
        )
        note = {"title": "EV charging needs attention", "message": message}
        for domain, service, data in (
            (
                "persistent_notification",
                "create",
                {**note, "notification_id": _CHECK_ID},
            ),
            ("notify", self.phone, note),
        ):
            key = (session_id or reason, domain)
            if key in self._delivered:
                continue
            try:
                await self.socket.request(
                    "call_service", domain=domain, service=service, service_data=data
                )
                self._delivered.add(key)
            except RuntimeError:
                _LOG.error("EV recovery alert delivery unconfirmed on %s", domain)

    async def drain(self) -> None:
        while self.tasks:
            batch = tuple(self.tasks)
            await asyncio.gather(*batch)
            # Already completed tasks may return before their discard callbacks
            # run. Remove only the completed batch, preserving any new stop tasks.
            self.tasks.difference_update(batch)

    async def close(self) -> None:
        self.ready = False
        self.guard.communication_lost()
        try:
            await self.drain()
        finally:
            self.guard.detach()


class EVGuardHost:
    """Keep the cutoff timer independent of forecasts and collector I/O."""

    def __init__(
        self,
        *,
        options: HomeAssistantAppOptions,
        token: str,
        checkpoint: Path,
        socket_factory: Callable = CoreSocket,
        confirmed_review: Callable[[datetime, dict], dict] | None = None,
    ):
        if options.ev_guard_enabled is not True:
            raise ValueError("EV guard is disabled")
        self._options, self._checkpoint = options, checkpoint
        self._open = lambda: socket_factory(token)
        self._closing = Event()
        self._confirmed_review = confirmed_review
        self._delivered: set[tuple[str, str]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connection: EVConnection | None = None
        self._thread = Thread(target=self._run, name="ev-guard", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def review(self, plan: dict) -> None:
        connection, loop = self._connection, self._loop
        if connection is not None and loop is not None and not self._closing.is_set():
            try:
                loop.call_soon_threadsafe(connection.review, plan)
            except RuntimeError:
                _LOG.warning("EV host unavailable, dropping review")

    def charger_reading(self, now: datetime) -> dict:
        """Expose only the latest direct AC reading to the five-minute review."""
        connection = self._connection
        if connection is None or not connection.ready or self._closing.is_set():
            return {}
        sample = connection.latest
        if sample is None or not timedelta(0) <= now - sample.reported_at <= timedelta(
            minutes=2
        ):
            return {}
        now = now.astimezone(UTC)
        return {
            "slot_utc": now.replace(
                minute=now.minute // 5 * 5, second=0, microsecond=0
            ),
            "last_reported": sample.reported_at,
            "power": sample.power_w,
            "unit": "W",
        }

    def stop(self) -> None:
        self._closing.set()
        if self._thread.is_alive():
            self._thread.join(timeout=30)
            if self._thread.is_alive():
                _LOG.error("EV shutdown incomplete. Check charger locally")

    def _run(self) -> None:
        asyncio.run(self._serve())

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        while not self._closing.is_set():
            try:
                async with self._open() as socket:
                    connection = EVConnection(
                        self._options,
                        self._checkpoint,
                        socket,
                        confirmed_review=self._confirmed_review,
                        delivered=self._delivered,
                    )
                    try:
                        await connection.connect()
                        await self._watch(connection)
                    finally:
                        self._connection = None
                        if hasattr(connection, "guard"):
                            await connection.close()
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                RuntimeError,
                OverflowError,
            ):
                _LOG.error("EV control unavailable. Check the car if charging")
            for _ in range(60):
                if self._closing.is_set():
                    return
                await asyncio.sleep(1)

    async def _watch(self, connection: EVConnection) -> None:
        closed = asyncio.create_task(connection.socket.wait_closed())
        try:
            until = self._loop.time() + 30
            first_refresh = True
            while not self._closing.is_set():
                done, _ = await asyncio.wait({closed}, timeout=1)
                if closed in done or self._closing.is_set():
                    return
                if self._connection is None:
                    self._connection = connection
                    _LOG.info(
                        "EV guard connected and monitoring. Session phase=%s",
                        connection.guard.state.phase,
                    )
                if self._loop.time() < until:
                    continue
                if (
                    first_refresh
                    or _station_refresh_window(connection.clock())
                    or (connection.guard.state.phase in _ACTIVE)
                ):
                    await connection.refresh()
                    if first_refresh:
                        _LOG.info(
                            "EV monitoring cycle complete. Fresh station feedback=%s",
                            connection.latest is not None,
                        )
                        first_refresh = False
                until = self._loop.time() + 30
        finally:
            closed.cancel()
            await asyncio.gather(closed, return_exceptions=True)
