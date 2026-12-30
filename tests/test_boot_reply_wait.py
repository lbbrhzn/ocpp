"""Commands after an OCPP 1.6 reconnect wait for the boot reply (#2319).

A charger that reconnects after a reboot sends BootNotification a few seconds
after the socket opens. Since 0.13.0 Home Assistant publishes availability on
that reconnect, so an automation can send a command before the boot exchange.
These tests fix the rules for holding such commands back:

- A non-urgent command waits until the boot reply has been sent on the new
  connection, or at most ``BOUND_MS`` after the connection opened.
- Messages from the charger are answered at once while a command waits.
- A waiting command is sent at most once, and only on the connection it was
  made for. It is dropped if that connection is replaced or lost, or if the
  caller gives up.
- A remote stop never waits.
- Another charger is not affected.

Time is virtual and traffic is observed at the socket, not at the service.
"""

import asyncio
from contextlib import suppress
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import ocpp.messages
import pytest
import websockets.asyncio.server
from websockets.exceptions import ConnectionClosedError
from websockets.protocol import State

from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ocpp import chargepoint, ocppv16
from custom_components.ocpp.const import (
    CONF_CPID,
    CONF_CPIDS,
    CONF_MONITORED_VARIABLES,
    CONF_NUM_CONNECTORS,
    CONF_WEBSOCKET_PING_INTERVAL,
    CONF_WEBSOCKET_PING_TIMEOUT,
    CONF_WEBSOCKET_PING_TRIES,
)

from .const import MOCK_CONFIG_CP_APPEND, MOCK_CONFIG_DATA

# The longest a command waits after a reconnect when no boot reply is sent.
BOUND_MS = 10_000
# The boot arrives 3.097 s after the socket opens in the #2319 reference log.
BOOT_MS = 3_097
PROFILE = {
    "chargingProfileId": 1,
    "stackLevel": 1,
    "chargingProfilePurpose": "ChargePointMaxProfile",
    "chargingProfileKind": "Absolute",
    "chargingSchedule": {
        "startSchedule": "2026-01-01T00:00:00Z",
        "chargingRateUnit": "A",
        "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 10}],
    },
}


async def drain():
    """Run every ready callback without moving the virtual clock."""
    for _ in range(80):
        await asyncio.sleep(0)


async def finished(task):
    """Return the command's result; fail if it still waits.

    asyncio.wait_for cannot time out here, because the clock is virtual.
    """
    await drain()
    assert task.done(), "the command is still waiting"
    return task.result()


class Clock:
    """Virtual loop time in milliseconds since the replacement socket opened."""

    def __init__(self, monkeypatch):
        """Patch the running loop's clock and the latency timer."""
        self.loop = asyncio.get_running_loop()
        self.base = self.loop.time()
        self.ms = -1_000
        self.rows = []
        monkeypatch.setattr(self.loop, "time", lambda: self.base + self.ms / 1000)
        monkeypatch.setattr(
            chargepoint, "time", SimpleNamespace(perf_counter=self.loop.time)
        )

    async def at(self, ms):
        """Move the clock forward to ``ms`` and run what became due."""
        assert ms >= self.ms
        self.ms = ms
        await drain()


class Wire:
    """One charger connection; it answers every CALL from HA at once."""

    subprotocol = "ocpp1.6"

    def __init__(self, clock, label, cp_id="fixture"):
        """Open the connection."""
        self.clock, self.label = clock, label
        self.request = SimpleNamespace(path="/" + cp_id)
        self.state = State.OPEN
        self.inbox = asyncio.Queue()
        self.pending = {}
        self.counter = 0
        # When set, writing the reply to BootNotification waits for it.
        self.boot_reply_written = None

    def log(self, kind, action):
        """Record one event at the socket with the current virtual time."""
        self.clock.rows.append((self.clock.ms, self.label, kind, action))

    async def recv(self):
        """Hand the next charger message to the integration."""
        message = await self.inbox.get()
        if message is None:
            raise ConnectionClosedError(None, None)
        return message

    def incoming(self, action, **data):
        """Queue a request from the charger."""
        self.counter += 1
        key = f"{self.label}{self.counter}"
        self.pending[key] = action
        self.log("in", action)
        self.inbox.put_nowait(json.dumps([2, key, action, data]))

    async def send(self, raw):
        """Record what HA writes and answer its CALLs as Accepted."""
        kind, key, value, *tail = json.loads(raw)
        if kind == 2:
            if self.state is not State.OPEN:
                self.log("refused", value)
                raise ConnectionClosedError(None, None)
            self.log("CALL", value)
            reply = {"status": "Accepted"}
            if value == "GetConfiguration":
                item = tail[0]["key"][0]
                reply = {
                    "configurationKey": [
                        {
                            "key": item,
                            "readonly": True,
                            "value": {
                                "ChargingScheduleAllowedChargingRateUnit": "Current,Power",
                                "ChargeProfileMaxStackLevel": "4",
                            }[item],
                        }
                    ]
                }
            self.inbox.put_nowait(json.dumps([3, key, reply]))
        else:
            action = self.pending.pop(key)
            if action == "BootNotification" and self.boot_reply_written:
                await self.boot_reply_written.wait()
            self.log("reply", action)

    async def ping(self):
        """Never answered; the tests end before the ping limit."""
        return asyncio.get_running_loop().create_future()

    def loss(self):
        """Drop the transport without a close frame."""
        self.state = State.CLOSED
        self.inbox.put_nowait(None)

    async def close(self, code=1000, reason=""):
        """Close from the HA side."""
        self.state = State.CLOSED
        self.inbox.put_nowait(None)

    def boot(self):
        """Send BootNotification as a rebooted charger does."""
        self.incoming(
            "BootNotification", chargePointVendor="test", chargePointModel="test"
        )


class Rig:
    """A set up integration with chargers that have completed their setup."""

    def __init__(self, hass, central, clock):
        """Hold the parts a test needs."""
        self.hass, self.central, self.clock = hass, central, clock
        self.tasks = []

    async def connect(self, label, cp_id="fixture"):
        """Open a connection and let the integration take it."""
        wire = Wire(self.clock, label, cp_id)
        self.tasks.append(asyncio.create_task(self.central.on_connect(wire)))
        await drain()
        return wire

    async def first_connection(self, cp_id="fixture"):
        """Connect a charger and complete its setup, as before an outage."""
        wire = await self.connect("A" if cp_id == "fixture" else "X", cp_id)
        cp = self.central.charge_points[cp_id]
        await cp.post_connect()
        await self.hass.async_block_till_done()
        assert cp.post_connect_success
        return cp, wire

    async def reconnect(self, cp, old, label="B"):
        """Lose ``old`` and open a replacement at virtual time 0."""
        old.loss()
        await drain()
        await self.hass.async_block_till_done()
        await self.clock.at(0)
        self.clock.rows.clear()
        wire = await self.connect(label)
        assert cp._connection is wire
        return wire

    async def run(self, coro):
        """Start a command the way an HA action does, at the current time."""
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        await drain()
        return task

    def calls(self, label=None):
        """Return the CALLs HA wrote, as (ms, socket, action)."""
        return [
            (ms, sock, action)
            for ms, sock, kind, action in self.clock.rows
            if kind == "CALL" and label in (None, sock)
        ]

    def replies(self):
        """Return the replies HA wrote, as (ms, socket, action)."""
        return [
            (ms, sock, action)
            for ms, sock, kind, action in self.clock.rows
            if kind == "reply"
        ]

    def arrivals(self):
        """Return the charger requests, as (ms, socket, action)."""
        return [
            (ms, sock, action)
            for ms, sock, kind, action in self.clock.rows
            if kind == "in"
        ]


@pytest.fixture
async def rig(hass, monkeypatch):
    """Two configured OCPP 1.6 chargers on a fake server, no network."""
    # A validation worker thread would not follow the virtual clock.
    monkeypatch.setattr(ocpp.messages, "ASYNC_VALIDATION", False)
    monkeypatch.setattr(
        websockets.asyncio.server,
        "serve",
        AsyncMock(
            return_value=SimpleNamespace(close=lambda: None, wait_closed=AsyncMock())
        ),
    )
    for name, result in {
        "get_supported_features": chargepoint.prof.CORE | chargepoint.prof.SMART,
        "get_number_of_connectors": 1,
        "get_heartbeat_interval": 3600,
        "get_supported_measurands": MOCK_CONFIG_CP_APPEND[CONF_MONITORED_VARIABLES],
        "set_standard_configuration": None,
    }.items():
        monkeypatch.setattr(ocppv16.ChargePoint, name, AsyncMock(return_value=result))
    settings = {**MOCK_CONFIG_CP_APPEND, CONF_NUM_CONNECTORS: 1}
    other = {**settings, CONF_CPID: "other_cpid"}
    data = {
        **MOCK_CONFIG_DATA,
        CONF_CPIDS: [{"fixture": settings}, {"other": other}],
        CONF_WEBSOCKET_PING_INTERVAL: 20,
        CONF_WEBSOCKET_PING_TIMEOUT: 20,
        CONF_WEBSOCKET_PING_TRIES: 2,
    }
    entry = MockConfigEntry(domain="ocpp", data=data, version=2, minor_version=0)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    clock = Clock(monkeypatch)
    rig = Rig(hass, hass.data["ocpp"][entry.entry_id], clock)
    yield rig
    for cp in list(rig.central.charge_points.values()):
        await cp.stop()
    for task in rig.tasks:
        task.cancel()
    for task in rig.tasks:
        with suppress(asyncio.CancelledError, Exception):
            await task
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "delay", [[], [{"delay": {"milliseconds": 1}}]], ids=["at-once", "delayed"]
)
async def test_automation_on_reconnect_waits_for_boot_reply(hass, rig, delay):
    """The #2319 sequence: the restored availability starts an automation.

    Its profile is sent right after the boot reply, once, on the new socket,
    also when the automation runs before reconnect() has finished.
    """
    cp, old = await rig.first_connection()
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "alias": "restore limit",
                    "triggers": [
                        {
                            "trigger": "state",
                            "entity_id": "switch.test_cpid_availability",
                            "from": "unavailable",
                            "to": ["on", "off"],
                        }
                    ],
                    "actions": [
                        *delay,
                        {
                            "action": "ocpp.set_charge_rate",
                            "data": {"devid": "test_cpid", "custom_profile": PROFILE},
                        },
                    ],
                }
            ]
        },
    )
    await hass.async_block_till_done()
    wire = await rig.reconnect(cp, old)
    await drain()
    await rig.clock.at(1)
    await rig.clock.at(BOOT_MS - 1)
    assert rig.calls() == [], "a command was sent before the boot reply"
    await rig.clock.at(BOOT_MS)
    wire.boot()
    await drain()
    await drain()
    assert rig.replies()[0] == (BOOT_MS, "B", "BootNotification")
    assert rig.calls() == [(BOOT_MS, "B", "SetChargingProfile")]
    order = [(kind, action) for _, _, kind, action in rig.clock.rows]
    assert order.index(("reply", "BootNotification")) < order.index(
        ("CALL", "SetChargingProfile")
    ), "the command overtook the boot reply"
    await rig.clock.at(BOUND_MS + 1)
    assert rig.calls() == [(BOOT_MS, "B", "SetChargingProfile")]


async def test_command_waits_until_the_boot_reply_is_written(hass, rig):
    """Receiving the boot is not enough: the reply must be on the wire first."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    wire.boot_reply_written = asyncio.Event()
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(BOOT_MS)
    wire.boot()
    await drain()
    await rig.clock.at(BOOT_MS + 500)
    assert rig.replies() == []
    assert rig.calls() == [], "the command overtook a boot reply still being written"
    wire.boot_reply_written.set()
    await drain()
    assert await finished(task)
    order = [(kind, action) for _, _, kind, action in rig.clock.rows]
    assert order[-2:] == [("reply", "BootNotification"), ("CALL", "SetChargingProfile")]


@pytest.mark.parametrize("delay_ms", [0, 22], ids=["immediate", "wallbox-2319"])
async def test_configuration_reads_also_wait(hass, rig, delay_ms):
    """Managed current reads the configuration first; those reads wait too."""
    cp, old = await rig.first_connection()
    cp._rate_units = cp._max_stack_level = None
    wire = await rig.reconnect(cp, old)
    if delay_ms:
        await rig.clock.at(delay_ms)
    task = await rig.run(cp.set_charge_rate(limit_amps=10, conn_id=0))
    await rig.clock.at(delay_ms + 1)
    assert rig.calls() == []
    await rig.clock.at(BOOT_MS)
    wire.boot()
    await drain()
    assert await finished(task)
    actions = [action for _, _, action in rig.calls("B")]
    assert actions[-1] == "SetChargingProfile"
    assert actions[:-1] == ["GetConfiguration", "GetConfiguration"]
    assert {ms for ms, _, _ in rig.calls()} == {BOOT_MS}


@pytest.mark.parametrize("boot_ms", [None, 35_000], ids=["silent", "late-boot"])
async def test_wait_is_bounded(hass, rig, boot_ms):
    """A charger that only reconnected, or boots late, is not waited for long."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(BOUND_MS - 1)
    assert rig.calls() == []
    await rig.clock.at(BOUND_MS)
    assert await finished(task)
    assert rig.calls() == [(BOUND_MS, "B", "SetChargingProfile")]
    if boot_ms is not None:
        await rig.clock.at(boot_ms)
        wire.boot()
        await drain()
        assert rig.calls() == [(BOUND_MS, "B", "SetChargingProfile")]


async def test_bound_counts_from_the_connection_not_the_command(hass, rig):
    """A command made 8 s after the reconnect waits 2 s, not another 10 s."""
    cp, old = await rig.first_connection()
    await rig.reconnect(cp, old)
    await rig.clock.at(8_000)
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(BOUND_MS - 1)
    assert rig.calls() == []
    await rig.clock.at(BOUND_MS)
    assert await finished(task)
    assert rig.calls() == [(BOUND_MS, "B", "SetChargingProfile")]


async def test_charger_messages_are_answered_while_a_command_waits(hass, rig):
    """Holding a command back never holds back a reply to the charger."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(500)
    wire.incoming("Heartbeat")
    await drain()
    await rig.clock.at(BOOT_MS)
    wire.boot()
    await drain()
    for delta, connector in [(78, 0), (102, 1)]:
        await rig.clock.at(BOOT_MS + delta)
        wire.incoming(
            "StatusNotification",
            connectorId=connector,
            errorCode="NoError",
            status="Available",
        )
        await drain()
    assert await finished(task)
    assert rig.replies() == rig.arrivals()
    assert rig.calls() == [(BOOT_MS, "B", "SetChargingProfile")]


async def test_command_is_dropped_when_the_connection_is_replaced(hass, rig):
    """A command made for B is never sent on B's successor C."""
    cp, old = await rig.first_connection()
    await rig.reconnect(cp, old)
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(2_000)
    newest = await rig.connect("C")
    assert cp._connection is newest
    assert task.done(), "the command still waits for a replaced connection"
    await rig.clock.at(2_000 + BOOT_MS)
    newest.boot()
    await drain()
    await rig.clock.at(2_000 + BOUND_MS + 1)
    assert task.cancelled() or task.exception() is not None or not task.result()
    assert rig.calls() == []
    assert ("C", "BootNotification") in [(s, a) for _, s, a in rig.replies()]


async def test_limit_with_held_reads_is_dropped_with_its_connection(hass, rig):
    """A limit whose configuration reads were held for B sends nothing on C."""
    cp, old = await rig.first_connection()
    cp._rate_units = cp._max_stack_level = None
    await rig.reconnect(cp, old)
    task = await rig.run(cp.set_charge_rate(limit_amps=10, conn_id=0))
    await rig.clock.at(2_000)
    newest = await rig.connect("C")
    newest.boot()
    await drain()
    await rig.clock.at(2_000 + BOUND_MS + 1)
    assert task.done()
    assert task.exception() is not None or not task.result()
    assert rig.calls() == []


async def test_limits_made_together_are_dropped_with_their_connection(hass, rig):
    """A limit queued behind another's held read sends nothing on B or on C."""
    cp, old = await rig.first_connection()
    cp._rate_units = cp._max_stack_level = None
    await rig.reconnect(cp, old)
    limits = [
        await rig.run(cp.set_charge_rate(limit_amps=amps, conn_id=0))
        for amps in (10, 8)
    ]
    await rig.clock.at(2_000)
    newest = await rig.connect("C")
    await rig.clock.at(2_000 + BOOT_MS)
    newest.boot()
    await drain()
    await rig.clock.at(2_000 + BOUND_MS + 1)
    assert rig.calls() == []
    assert all(task.done() and task.exception() for task in limits)


async def test_queued_command_does_not_precede_the_next_boot(hass, rig):
    """A command queued on B after its boot is not sent on C before C's boot."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    wire.boot()
    await drain()
    await cp._call_lock.acquire()
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    newest = await rig.connect("C")
    assert cp._connection is newest
    cp._call_lock.release()
    await drain()
    assert rig.calls() == [], "the command was sent before C's boot reply"
    assert task.done()
    assert task.exception() is not None


async def test_teardown_with_an_open_socket_drops_the_command(hass, rig):
    """Ending the session drops a waiting command before the socket closes."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    closing = asyncio.Event()
    close = wire.close

    async def slow_close(code=1000, reason=""):
        await closing.wait()
        await close(code, reason)

    wire.close = slow_close
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    for child in cp.tasks:
        child.cancel()
    await drain()
    still_open, dropped = wire.state is State.OPEN, task.done()
    sent = rig.calls()
    # Close before asserting, so a failure cannot leave the teardown waiting.
    closing.set()
    await drain()
    assert still_open
    assert sent == [], "the command was sent on a session that ended"
    assert dropped, "the command still waits for a session that ended"
    assert task.exception() is not None or not task.result()
    assert rig.calls() == []


async def test_command_is_dropped_when_the_connection_is_lost(hass, rig):
    """With no connection left, the waiting command fails and is never sent."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(1_000)
    wire.loss()
    await drain()
    assert task.done(), "the command still waits for a connection that is gone"
    await rig.clock.at(BOUND_MS + 1)
    assert task.cancelled() or task.exception() is not None or not task.result()
    assert [row for row in rig.clock.rows if row[2] in ("CALL", "refused")] == []


async def test_cancelled_command_is_never_sent(hass, rig):
    """A caller that gives up while waiting leaves nothing behind to send."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    task = await rig.run(
        asyncio.wait_for(cp.set_charge_rate(profile=PROFILE, conn_id=0), 2)
    )
    await rig.clock.at(2_000)
    assert task.done()
    with pytest.raises(TimeoutError):
        task.result()
    await rig.clock.at(BOOT_MS)
    wire.boot()
    await drain()
    await rig.clock.at(BOUND_MS + 1)
    assert rig.calls() == []


async def test_remote_start_is_sent_after_the_boot(hass, rig):
    """The boot a remote start waited for does not make it stale."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    await rig.clock.at(1_000)
    task = await rig.run(cp.start_transaction(1))
    await rig.clock.at(BOOT_MS - 1)
    assert rig.calls() == []
    await rig.clock.at(BOOT_MS)
    wire.boot()
    await drain()
    assert await finished(task)
    assert rig.calls() == [(BOOT_MS, "B", "RemoteStartTransaction")]


async def test_remote_start_is_dropped_when_a_session_ran_meanwhile(hass, rig):
    """A session that starts while the remote start waits still cancels it."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    task = await rig.run(cp.start_transaction(1))
    await rig.clock.at(BOOT_MS)
    assert cp.on_start_transaction(1, "synthetic", 12000).transaction_id > 0
    wire.boot()
    await drain()
    assert task.done()
    assert "session changed" in str(task.exception())
    assert rig.calls() == []


async def test_session_ending_after_the_boot_drops_a_queued_command(hass, rig):
    """A released command queued behind another is not sent on an ended session."""
    cp, old = await rig.first_connection()
    wire = await rig.reconnect(cp, old)
    closing = asyncio.Event()
    close = wire.close

    async def slow_close(code=1000, reason=""):
        await closing.wait()
        await close(code, reason)

    wire.close = slow_close
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await cp._call_lock.acquire()
    wire.boot()
    await drain()
    for child in cp.tasks:
        child.cancel()
    await drain()
    still_open = wire.state is State.OPEN
    cp._call_lock.release()
    await drain()
    sent = rig.calls()
    closing.set()
    await drain()
    assert still_open
    assert sent == [], "the command was sent on a session that ended"
    assert task.done()
    assert task.exception() is not None


async def test_remote_stop_is_not_held_back(hass, rig):
    """Stopping a running session goes out at once, even before the boot."""
    cp, old = await rig.first_connection()
    tx = cp.on_start_transaction(1, "synthetic", 12000).transaction_id
    assert tx > 0
    await hass.async_block_till_done()
    await rig.reconnect(cp, old)
    task = await rig.run(cp.stop_transaction(1))
    await rig.clock.at(1)
    assert await finished(task)
    assert rig.calls() == [(0, "B", "RemoteStopTransaction")]


async def test_another_charger_is_not_held_back(hass, rig):
    """One charger's reconnect does not delay commands to another."""
    cp, old = await rig.first_connection()
    other, _ = await rig.first_connection("other")
    await rig.reconnect(cp, old)
    task = await rig.run(other.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(1)
    assert await finished(task)
    assert rig.calls() == [(0, "X", "SetChargingProfile")]


async def test_first_connection_is_not_held_back(hass, rig):
    """Only a replacement connection waits; setup after a boot is unchanged."""
    cp, _ = await rig.first_connection()
    rig.clock.rows.clear()
    await rig.clock.at(0)
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(1)
    assert await finished(task)
    assert rig.calls() == [(0, "A", "SetChargingProfile")]


async def test_ocpp_201_is_not_held_back(hass, rig, monkeypatch):
    """Only OCPP 1.6 waits: a 2.0.1 stop may first have to read the inventory."""
    cp, old = await rig.first_connection()
    reconnect = cp.reconnect

    async def as_201(connection):
        monkeypatch.setattr(cp, "_ocpp_version", "2.0.1")
        await reconnect(connection)

    monkeypatch.setattr(cp, "reconnect", as_201)
    await rig.reconnect(cp, old)
    # The library picks its message schema by version; the test speaks 1.6.
    monkeypatch.setattr(cp, "_ocpp_version", "1.6")
    task = await rig.run(cp.set_charge_rate(profile=PROFILE, conn_id=0))
    await rig.clock.at(1)
    assert await finished(task)
    assert rig.calls() == [(0, "B", "SetChargingProfile")]
