"""Remote stops must keep their original target through the OCPP call queue."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
import pytest
from websockets.protocol import State

from custom_components.ocpp.const import DOMAIN
from custom_components.ocpp.enums import HAChargerSession as Session, HAChargerStatuses
from custom_components.ocpp.switch import SWITCHES, ChargePointSwitch

from .test_get_composite_schedule import station  # noqa: F401
from .test_v16_transaction_identity import _meter_values


@pytest.fixture
def charger(station):  # noqa: F811
    """Use real serialization, call locking and responses with a fake transport."""
    cp, _, frames = station()
    cp.num_connectors = 2
    cp._active_tx[1] = cp.active_transaction_id = 42
    cp._connection.reply = {"status": "Accepted"}
    return cp, frames


@pytest.mark.parametrize("connector", [None, 2])
async def test_remote_stop_while_finishing(charger, connector):
    """A new session can be stopped before it reports any status."""
    cp, frames = charger
    cp.on_status_notification(1, "NoError", "Charging")
    first = cp.on_start_transaction(2, "tag", 0).transaction_id
    cp.on_status_notification(2, "NoError", "Finishing")

    assert await cp.stop_transaction(connector) is True
    assert frames == []
    assert cp._active_tx[2] == first

    cp.on_stop_transaction(meter_stop=5000, timestamp=None, transaction_id=first)
    second = cp.on_start_transaction(2, "tag", 5000).transaction_id
    assert await cp.stop_transaction(connector) is True
    assert frames == [("RemoteStopTransaction", {"transactionId": second})]


@pytest.mark.parametrize("status", [None, "Charging", "SuspendedEV", "SuspendedEVSE"])
async def test_remote_stop_running_connector(charger, status):
    """A finishing neighbour must not block a stop, even without a status."""
    cp, frames = charger
    if status is None:
        assert cp._metrics[(1, HAChargerStatuses.status_connector)].value is None
    else:
        cp.on_status_notification(1, "NoError", "Finishing")
        cp.on_status_notification(1, "NoError", status)
    cp._active_tx[2] = 43
    cp.on_status_notification(2, "NoError", "Finishing")
    assert await cp.stop_transaction(1) is True
    assert frames == [("RemoteStopTransaction", {"transactionId": 42})]


@pytest.mark.parametrize("boundary", ["boot", "reconnect"])
async def test_stale_finishing(charger, boundary):
    """The last displayed status cannot suppress a stop after boot or reconnect."""
    cp, frames = charger
    cp.on_status_notification(1, "NoError", "Finishing")
    if boundary == "boot":
        cp.post_connect_success = True  # Setup is complete before the unsolicited boot.
        cp.on_boot_notification()
    else:

        async def skip_listeners(tasks):
            for task in tasks:
                task.close()

        cp._connection.close = AsyncMock()
        with patch.object(cp, "run", skip_listeners):
            await cp.reconnect(SimpleNamespace(**vars(cp._connection)))

    assert await cp.stop_transaction(1) is True
    assert frames == [("RemoteStopTransaction", {"transactionId": 42})]


async def test_finishing_before_adoption(charger):
    """A late status without an active transaction cannot bind to a later sample."""
    cp, frames = charger
    cp._clear_transaction_state(1, 42)
    cp.on_status_notification(1, "NoError", "Finishing")
    cp.on_meter_values(**_meter_values(43))
    assert await cp.stop_transaction(1) is True
    assert frames == [("RemoteStopTransaction", {"transactionId": 43})]


async def test_finishing_tracks_legacy_transaction(charger):
    """A single-port station can change its global ID without a new status."""
    cp, frames = charger
    cp.num_connectors = 1
    cp._active_tx.clear()
    cp.on_status_notification(1, "NoError", "Finishing")
    assert await cp.stop_transaction() is True
    assert not frames
    cp.active_transaction_id = 43
    assert await cp.stop_transaction() is True
    assert frames == [("RemoteStopTransaction", {"transactionId": 43})]


@pytest.mark.parametrize("state", [State.OPEN, State.CLOSING, State.CLOSED])
async def test_offline_finishing(charger, state):
    """A finishing status must not hide a disconnected charger."""
    cp, frames = charger
    cp.on_status_notification(1, "NoError", "Finishing")
    if state is State.OPEN:
        cp.status = STATE_UNAVAILABLE
    else:
        # The socket can close before the session cleanup updates HA.
        assert cp.status != STATE_UNAVAILABLE
        cp._connection.state = state
    with pytest.raises(HomeAssistantError, match="Remote stop not sent"):
        await cp.stop_transaction(1)
    assert not frames
    assert not cp._send_checks


async def test_charge_control_finishing(charger):
    """Turning Charge Control off again leaves the session open for its stop."""
    cp, frames = charger
    central = cp.hass.data[DOMAIN][cp.entry.entry_id]
    control = next(d for d in SWITCHES if d.key == "charge_control")
    switch = ChargePointSwitch(central, cp.settings.cpid, control, connector_id=1)
    cp.on_status_notification(1, "NoError", "Charging")
    assert switch.is_on
    await switch.async_turn_off()
    cp.on_status_notification(1, "NoError", "Finishing")
    assert not switch.is_on
    await switch.async_turn_off()
    assert frames == [("RemoteStopTransaction", {"transactionId": 42})]
    assert cp._active_tx == {1: 42}


async def test_two_queued_stops(charger):
    """Finishing between two queued stops suppresses only the second frame."""
    cp, frames = charger
    send = cp._connection.send

    async def send_and_finish(message):
        await send(message)
        cp.on_status_notification(1, "NoError", "Finishing")

    cp._connection.send = send_and_finish
    async with asyncio.timeout(4):
        async with cp._call_lock:
            first = asyncio.create_task(cp.stop_transaction(1))
            second = asyncio.create_task(cp.stop_transaction(1))
            while len(cp._send_checks) < 2 and not (first.done() or second.done()):
                await asyncio.sleep(0)
            assert len(cp._send_checks) == 2
        assert await asyncio.gather(first, second) == [True, True]
    assert frames == [("RemoteStopTransaction", {"transactionId": 42})]
    assert cp._active_tx == {1: 42}
    assert not cp._send_checks


@pytest.mark.parametrize("connector", [None, 1])
@pytest.mark.parametrize(
    "change",
    [
        "ended",
        "lost_mapping",
        "map_to_metric",
        "moved",
        "replaced",
        "connection",
        "reconnecting",
        "boot",
        "unavailable",
        "held",
        "duplicate",
        "held_metric",
        "conflict",
        "reused",
        "new_start",
        "unchanged",
        "paused",
        "finishing",
        "reading",
        "neighbour",
        "cancel",
    ],
)
async def test_queued_stop(charger, connector, change):
    """Observe the actual frame, or the HA failure and absence of any frame."""
    cp, frames = charger
    waiting = asyncio.Event()

    class Queue(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    cp._call_lock = Queue()
    if change == "new_start":
        cp._tx_started_at[1] = 100
    async with asyncio.timeout(4):
        async with cp._call_lock:
            pending = asyncio.create_task(cp.stop_transaction(connector))
            pending.add_done_callback(lambda _: waiting.set())
            await waiting.wait()
            if pending.done():
                pytest.fail(f"Stop bypassed the queue: {pending.result()}")
            if change == "ended":
                cp._clear_transaction_state(1, 42)
            elif change == "map_to_metric":
                cp._metrics[(1, Session.transaction_id)].value = 42
                cp._active_tx.clear()
            elif change == "lost_mapping":
                cp.num_connectors = 1
                cp._active_tx.clear()
            elif change == "moved":
                cp._active_tx = {2: 42}
            elif change == "replaced":
                cp._active_tx[1] = 43
            elif change == "connection":
                cp._connection = SimpleNamespace(**vars(cp._connection))
            elif change == "reconnecting":
                cp._reconnect_token = object()
            elif change == "boot":
                cp.charger_generation += 1
            elif change == "unavailable":
                cp.status = STATE_UNAVAILABLE
            elif change == "held":
                cp._tx_indeterminate.add(1)
            elif change == "duplicate":
                cp._active_tx[2] = 42
            elif change == "held_metric":
                cp._tx_indeterminate.add(2)
                cp._metrics[(2, Session.transaction_id)].value = 42
            elif change == "conflict":
                cp._metrics[(1, Session.transaction_id)].value = 43
            elif change == "reused":
                cp._clear_transaction_state(1, 42)
                cp._ended_tx.clear()
                cp._active_tx[1] = 42
            elif change == "new_start":
                cp._tx_started_at[1] = 200
            elif change == "paused":
                cp.on_status_notification(1, "NoError", "SuspendedEV")
            elif change == "finishing":
                cp.on_status_notification(1, "NoError", "Finishing")
            elif change == "reading":
                with patch.object(cp, "get_ha_metric", return_value=None):
                    cp.on_meter_values(**_meter_values(42))
                assert cp._tx_started_at[1] is not None
            elif change == "neighbour":
                cp._active_tx[2] = cp.active_transaction_id = 43
            elif change == "cancel":
                pending.cancel()
        if change in {"unchanged", "paused", "reading", "neighbour"}:
            assert await pending
            assert frames == [("RemoteStopTransaction", {"transactionId": 42})]
        elif change == "finishing":
            assert await pending is True
            assert not frames
            assert cp._active_tx == {1: 42}
        elif change == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert not frames
        else:
            with pytest.raises(HomeAssistantError, match="Remote stop not sent"):
                await pending
            assert not frames
        assert not cp._send_checks


async def test_legacy_target(charger):
    """Permit single-port legacy stops but never guess between connectors."""
    cp, frames = charger
    cp._active_tx.clear()
    with pytest.raises(HomeAssistantError, match="Remote stop not sent"):
        await cp.stop_transaction()
    assert not frames
    cp.num_connectors = 1
    assert await cp.stop_transaction()
    assert frames == [("RemoteStopTransaction", {"transactionId": 42})]


async def test_duplicate_at_request(charger):
    """A duplicate ID is ambiguous even before the command enters the queue."""
    cp, frames = charger
    cp._active_tx[2] = 42
    with pytest.raises(HomeAssistantError, match="Remote stop not sent"):
        await cp.stop_transaction(1)
    assert not frames


async def test_independent_stops(charger):
    """Only invalidate the stop whose transaction ended."""
    cp, frames = charger
    cp._active_tx[2] = 43
    async with cp._call_lock:
        first = asyncio.create_task(cp.stop_transaction(1))
        second = asyncio.create_task(cp.stop_transaction(2))
        async with asyncio.timeout(3):
            while len(cp._send_checks) < 2 and not (first.done() or second.done()):
                await asyncio.sleep(0)
        cp._clear_transaction_state(1, 42)
    with pytest.raises(HomeAssistantError, match="Remote stop not sent"):
        await first
    assert await second
    assert frames == [("RemoteStopTransaction", {"transactionId": 43})]
    assert not cp._send_checks


async def test_stale_global_id(charger):
    """A retained legacy ID must not revive an ended transaction."""
    cp, frames = charger
    cp.num_connectors = 1
    cp._clear_transaction_state(1, 42)
    with pytest.raises(HomeAssistantError, match="Remote stop not sent"):
        await cp.stop_transaction(1)
    cp.active_transaction_id = 0
    assert await cp.stop_transaction(1)
    assert not frames


@pytest.mark.parametrize(
    "change", ["neighbour", "lost_metric", "legacy_changed", "legacy_delayed"]
)
async def test_global_stop_evidence(charger, change):
    """Preserve a unique metric owner and reject a weaker or changed target."""
    cp, frames = charger
    cp._active_tx.clear()
    if change.startswith("legacy_"):
        cp.num_connectors = 1
    else:
        cp._metrics[(1, Session.transaction_id)].value = 42
    async with cp._call_lock:
        pending = asyncio.create_task(cp.stop_transaction())
        async with asyncio.timeout(3):
            while not cp._send_checks and not pending.done():
                await asyncio.sleep(0)
        if change == "neighbour":
            cp._active_tx[2] = cp.active_transaction_id = 43
        elif change == "lost_metric":
            cp._metrics[(1, Session.transaction_id)].value = 0
            cp.num_connectors = 1
        else:
            cp.active_transaction_id = 43
            if change == "legacy_delayed":
                cp._metrics[(1, Session.transaction_id)].value = 42
    if change == "neighbour":
        assert await pending
        assert frames == [("RemoteStopTransaction", {"transactionId": 42})]
    else:
        with pytest.raises(HomeAssistantError, match="Remote stop not sent"):
            await pending
        assert not frames
