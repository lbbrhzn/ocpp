"""A boot notification that Home Assistant asked for is not a reboot."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.exceptions import HomeAssistantError
from ocpp.exceptions import InternalError
from ocpp.messages import CallError, CallResult, validate_payload
import pytest
from websockets.protocol import State

from custom_components.ocpp import chargepoint
from custom_components.ocpp.enums import HAChargerSession as Session

from .test_v16_periodic_register import _reading
from .test_v16_transaction_identity import _mk_cp, _settle


def _boot(cp):
    return cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")


class _Charger:
    """A charge point with one session at 101 kWh and a scripted transport."""

    def __init__(self, hass, cp, tx):
        self.hass, self.cp, self.tx = hass, cp, tx
        self.sent = []
        self.connect()

    def connect(self):
        """Record what is sent on the current connection."""

        async def send(message):
            self.sent.append(json.loads(message))

        self.cp._connection = SimpleNamespace(
            state=State.OPEN, send=send, close=AsyncMock()
        )

    def start(self, custom=False):
        """Start a boot request, which may have to wait before it is sent."""
        return asyncio.create_task(
            self.cp.trigger_custom_message("BootNotification")
            if custom
            else self.cp.trigger_boot_notification()
        )

    async def is_sent(self, count=1):
        """Wait until the charger has received this many requests."""
        async with asyncio.timeout(5):
            while len(self.sent) < count:
                await asyncio.sleep(0.01)

    async def request(self, custom=False):
        """Send a boot request and wait until it is on its way."""
        count = len(self.sent) + 1
        task = self.start(custom)
        await self.is_sent(count)
        return task

    def answer(self, status):
        """Reply to the last request, with an error if there is no status."""
        unique_id = self.sent[-1][1]
        self.cp._response_queue.put_nowait(
            CallResult(unique_id, {"status": status})
            if status
            else CallError(unique_id, "InternalError", "", {})
        )

    async def order_kept(self):
        """Tell whether a delayed, lower total is still recognized."""
        await self.hass.async_block_till_done()
        self.cp.on_meter_values(1, [_reading(2, 100.5)], transaction_id=self.tx)
        return self.cp._metrics[(1, Session.session_energy)].value == 1


@pytest.fixture
async def charger(hass):
    """Return a connected charger with an active session."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_meter_values(1, [_reading(13, 101)], transaction_id=tx)
    return _Charger(hass, cp, tx)


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("report_first", [False, True])
async def test_requested_boot_keeps_register_order(charger, custom, report_first):
    """The report can arrive on either side of the trigger reply."""
    cp = charger.cp
    generation = cp.charger_generation
    task = await charger.request(custom)
    if report_first:
        _boot(cp)
    charger.answer("Accepted")
    assert await task
    if not report_first:
        _boot(cp)
    assert cp.charger_generation == generation + 1
    assert await charger.order_kept()
    cp.notify_ha.assert_not_awaited()

    # One request covers one report. The next one is a reboot.
    _boot(cp)
    assert not await charger.order_kept()
    cp.notify_ha.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["Rejected", "NotImplemented", None, "timeout"])
@pytest.mark.parametrize("report", ["before", "after"])
async def test_unaccepted_request_leaves_a_real_boot(charger, outcome, report):
    """Without an accepted request, the boot is the charger's own."""
    cp = charger.cp
    if outcome == "timeout":
        cp._response_timeout = 0.05
    task = await charger.request()
    if report == "before":
        _boot(cp)
        cp.notify_ha.assert_not_called()
    if outcome == "timeout":
        with pytest.raises(TimeoutError):
            await task
    elif outcome is None:
        charger.answer(outcome)
        with pytest.raises(InternalError):
            await task
    else:
        charger.answer(outcome)
        assert not await task
    if report == "after":
        assert await charger.order_kept()
        _boot(cp)
    assert not await charger.order_kept()
    cp.notify_ha.assert_awaited_once()


async def test_readings_after_an_early_boot_keep_their_order(charger):
    """Rejecting the request only forgets the order from before the boot."""
    cp = charger.cp
    task = await charger.request()
    _boot(cp)
    cp.on_meter_values(1, [_reading(20, 102)], transaction_id=charger.tx)
    charger.answer("Rejected")
    assert not await task
    cp.on_meter_values(1, [_reading(15, 101.5)], transaction_id=charger.tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    await charger.hass.async_block_till_done()


async def test_boot_before_the_request_is_sent(charger):
    """A boot cannot answer a request that still waits for its turn."""
    cp = charger.cp
    async with cp._call_lock:
        task = charger.start()
        await asyncio.sleep(0.05)
        assert not charger.sent
        _boot(cp)
        assert not await charger.order_kept()
        cp.notify_ha.assert_awaited_once()
    await charger.is_sent()
    charger.answer("Accepted")
    assert await task
    cp.on_meter_values(1, [_reading(13, 101)], transaction_id=charger.tx)
    _boot(cp)
    assert await charger.order_kept()
    cp.notify_ha.assert_awaited_once()


async def test_cancelled_request_leaves_a_real_boot(charger):
    """The setup gives up on its request after a few seconds."""
    task = await charger.request()
    _boot(charger.cp)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not await charger.order_kept()
    charger.cp.notify_ha.assert_awaited_once()


async def test_rejected_request_does_not_skip_setup(charger):
    """A boot during the first setup still completes that setup."""
    charger.cp.post_connect_success = False
    task = await charger.request()
    _boot(charger.cp)
    charger.answer("Rejected")
    await task
    await charger.hass.async_block_till_done()
    charger.cp.post_connect.assert_awaited_once()


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("report_first", [False, True])
async def test_requested_boot_completes_the_setup(charger, custom, report_first):
    """A requested boot is not a reboot, but an unfinished setup is run again."""
    cp = charger.cp
    cp.post_connect_success = False
    task = await charger.request(custom)
    if report_first:
        _boot(cp)
        cp.post_connect.assert_not_called()
    charger.answer("Accepted")
    assert await task
    if not report_first:
        cp.post_connect.assert_not_called()
        _boot(cp)
    await charger.hass.async_block_till_done()
    cp.post_connect.assert_awaited_once()
    cp.notify_ha.assert_not_awaited()


@pytest.mark.parametrize("report_first", [False, True])
async def test_requested_boot_does_not_start_a_second_setup(charger, report_first):
    """A running setup is left to finish, and runs once more if it fails."""
    cp = charger.cp
    del cp.post_connect
    cp.post_connect_success = False
    finish = asyncio.Event()
    started = 0

    async def fetch():
        nonlocal started
        started += 1
        await finish.wait()
        raise TimeoutError

    cp.fetch_supported_features = fetch

    async def requested_boot():
        task = await charger.request()
        if report_first:
            _boot(cp)
        charger.answer("Accepted")
        assert await task
        if not report_first:
            _boot(cp)
        await asyncio.sleep(0)

    await requested_boot()
    assert started == 1
    await requested_boot()
    assert started == 1
    finish.set()
    await charger.hass.async_block_till_done()
    assert started == 2
    await requested_boot()
    assert started == 3
    await charger.hass.async_block_till_done()
    cp.notify_ha.assert_not_awaited()


@pytest.mark.parametrize("fails", [False, True])
async def test_monitor_does_not_start_a_second_setup(charger, monkeypatch, fails):
    """The check after ten seconds waits for a running setup to end."""
    cp = charger.cp
    monkeypatch.setattr(chargepoint, "MONITOR_BACKSTOP_DELAY", 0)
    cp._connection.state = State.CLOSED
    cp.post_connect_success = False
    end = asyncio.Event()
    started = 0

    async def setup():
        nonlocal started
        started += 1
        cp._setup = (cp._connection, asyncio.current_task())
        await end.wait()
        cp.post_connect_success = not fails or started > 1

    cp.post_connect = setup
    charger.hass.async_create_task(cp.post_connect())
    await cp.monitor_connection()
    assert started == 1
    # Only the monitor's own loop needed a closed connection to end.
    cp._connection.state = State.OPEN
    end.set()
    await charger.hass.async_block_till_done()
    assert started == (2 if fails else 1)


async def test_failed_setup_is_not_repeated_on_a_new_connection(charger):
    """A reconnect starts its own setup."""
    cp = charger.cp
    cp.post_connect_success = False
    end = asyncio.Event()
    old_setup = asyncio.create_task(end.wait())
    cp._setup = (cp._connection, old_setup)
    cp._complete_setup()
    await _reconnect(cp)
    cp._connection.state = State.OPEN
    end.set()
    await old_setup
    await asyncio.sleep(0)
    await charger.hass.async_block_till_done()
    cp.post_connect.assert_not_called()


async def test_failed_setup_is_not_repeated_after_the_connection_closed(charger):
    """A setup that ends after a disconnect must not mark the charger available."""
    cp = charger.cp
    cp.post_connect_success = False
    end = asyncio.Event()
    old_setup = asyncio.create_task(end.wait())
    cp._setup = (cp._connection, old_setup)
    cp._complete_setup()
    cp._connection.state = State.CLOSED
    end.set()
    await old_setup
    await asyncio.sleep(0)
    await charger.hass.async_block_till_done()
    cp.post_connect.assert_not_called()


async def test_two_requests_in_one_iteration_start_one_setup(charger):
    """The first setup is recorded before the second caller looks for it."""
    cp = charger.cp
    del cp.post_connect
    cp.post_connect_success = False
    finish = asyncio.Event()
    cp.fetch_supported_features = AsyncMock(side_effect=finish.wait)
    cp.get_number_of_connectors = AsyncMock(side_effect=TimeoutError)
    cp._complete_setup()
    cp._complete_setup()
    await asyncio.sleep(0)
    cp.fetch_supported_features.assert_awaited_once()
    cp.post_connect_success = True
    finish.set()
    await charger.hass.async_block_till_done()


async def test_setup_on_an_old_connection_does_not_block_a_new_one(charger):
    """A setup is not cancelled when its connection is replaced."""
    cp = charger.cp
    cp.post_connect_success = False
    old_setup = asyncio.create_task(asyncio.Event().wait())
    cp._setup = (cp._connection, old_setup)
    await _reconnect(cp)
    charger.connect()
    task = await charger.request()
    charger.answer("Accepted")
    assert await task
    _boot(cp)
    await charger.hass.async_block_till_done()
    cp.post_connect.assert_awaited_once()
    old_setup.cancel()


async def test_report_after_the_wait_is_a_reboot(charger):
    """An accepted request does not excuse a reboot much later."""
    cp = charger.cp
    for _ in range(3):
        task = await charger.request()
        charger.answer("Accepted")
        assert await task
        for request in cp._boot_requests:
            request.deadline = 0
    assert len(cp._boot_requests) == 1
    _boot(cp)
    assert not await charger.order_kept()
    cp.notify_ha.assert_awaited_once()


async def test_two_accepted_requests_cover_two_reports(charger):
    """Each accepted request excuses a single report."""
    cp = charger.cp
    for custom in (False, True):
        task = await charger.request(custom)
        charger.answer("Accepted")
        assert await task
    for _ in range(2):
        _boot(cp)
        assert await charger.order_kept()
    cp.notify_ha.assert_not_awaited()
    assert not cp.triggered_boot_notification
    _boot(cp)
    assert not await charger.order_kept()
    cp.notify_ha.assert_awaited_once()


@pytest.mark.parametrize(
    "answers", [("Accepted", "Rejected"), ("Rejected", "Accepted")]
)
async def test_requests_do_not_overlap(charger, monkeypatch, answers):
    """The next request waits until the answer to the first has been handled."""
    cp = charger.cp
    validated = asyncio.Event()

    async def validate(message, version):
        if isinstance(message, CallResult):
            await validated.wait()
        await validate_payload(message, version)

    monkeypatch.setattr("ocpp.charge_point.validate_payload", validate)
    first = await charger.request()
    second = charger.start()
    charger.answer(answers[0])
    await asyncio.sleep(0.05)
    assert len(charger.sent) == 1
    validated.set()
    await charger.is_sent(2)
    # Either request can be the accepted one, and explains this report.
    _boot(cp)
    charger.answer(answers[1])
    assert [await first, await second] == [answer == "Accepted" for answer in answers]
    assert await charger.order_kept()
    cp.notify_ha.assert_not_awaited()
    assert not cp._boot_requests


async def _reconnect(cp):
    async def no_ws(tasks):
        for task in tasks:
            task.close()

    cp.run = no_ws
    await cp.reconnect(SimpleNamespace(state=State.CLOSED, close=AsyncMock()))


@pytest.mark.parametrize("answered", [False, True])
async def test_reconnect_forgets_the_request(charger, answered):
    """The register order survives a reconnect, the boot request does not."""
    cp = charger.cp
    task = await charger.request()
    if answered:
        charger.answer("Accepted")
        assert await task
    await _reconnect(cp)
    if not answered:
        charger.answer("Accepted")
        assert not await task
    assert not cp.triggered_boot_notification
    assert await charger.order_kept()
    _boot(cp)
    assert not await charger.order_kept()
    cp.notify_ha.assert_awaited_once()


async def test_waiting_request_is_not_sent_on_a_new_connection(charger):
    """It was meant for the connection that has just gone."""
    cp = charger.cp
    async with cp._call_lock:
        task = charger.start()
        await asyncio.sleep(0.05)
        await _reconnect(cp)
        charger.connect()
    with pytest.raises(HomeAssistantError, match="connection changed"):
        await task
    assert not charger.sent
    _boot(cp)
    assert not await charger.order_kept()
    cp.notify_ha.assert_awaited_once()


async def test_reconnect_after_an_unanswered_report(charger):
    """A boot whose request was never answered counts as a reboot."""
    cp = charger.cp
    task = await charger.request()
    _boot(cp)
    await _reconnect(cp)
    cp.on_meter_values(1, [_reading(3, 100.7)], transaction_id=charger.tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.7)
    charger.answer("Rejected")
    assert not await task
    await charger.hass.async_block_till_done()
    cp.notify_ha.assert_awaited_once()
    # The late reply must not clear the order that this connection has built.
    cp.on_meter_values(1, [_reading(2, 100.5)], transaction_id=charger.tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.7)


async def test_reconnect_keeps_the_order_after_the_report(charger):
    """Readings between the boot and the reconnect still have an order."""
    cp = charger.cp
    task = await charger.request()
    _boot(cp)
    cp.on_meter_values(1, [_reading(20, 102)], transaction_id=charger.tx)
    await _reconnect(cp)
    cp.on_meter_values(1, [_reading(15, 101.5)], transaction_id=charger.tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    charger.answer("Rejected")
    assert not await task
    await charger.hass.async_block_till_done()
    cp.notify_ha.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["rejected", "reconnect"])
async def test_order_after_a_real_boot_that_moved_the_clock(charger, outcome):
    """An advance after the boot keeps its own place, at the charger's new time."""
    cp = charger.cp
    task = await charger.request()
    _boot(cp)
    cp.on_meter_values(1, [_reading(5, 102)], transaction_id=charger.tx)
    if outcome == "reconnect":
        await _reconnect(cp)
    charger.answer("Rejected")
    assert not await task
    cp.on_meter_values(1, [_reading(4, 101.5)], transaction_id=charger.tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    cp.on_meter_values(1, [_reading(7, 103)], transaction_id=charger.tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await charger.hass.async_block_till_done()


@pytest.mark.parametrize("stamp, kwh", [(13, 101), (5, 100.5), (2, 100.8)])
async def test_readings_after_a_real_boot_count_at_once(charger, stamp, kwh):
    """A reading is not held back while the request is unanswered."""
    cp = charger.cp
    task = await charger.request()
    _boot(cp)
    cp.on_meter_values(1, [_reading(stamp, kwh)], transaction_id=charger.tx)
    charger.answer("Rejected")
    assert not await task
    energy = cp._metrics[(1, Session.session_energy)]
    assert energy.value == pytest.approx(kwh - 100)
    cp.on_meter_values(1, [_reading(1, 100.4)], transaction_id=charger.tx)
    assert energy.value == pytest.approx(kwh - 100)
    await charger.hass.async_block_till_done()


async def test_order_after_a_real_boot_with_two_clock_changes(charger):
    """The latest time since the boot is kept, also after another change."""
    cp = charger.cp
    task = await charger.request()
    _boot(cp)
    cp.on_meter_values(1, [_reading(7, 102)], transaction_id=charger.tx)
    cp.on_meter_values(1, [_reading(5, 103)], transaction_id=charger.tx)
    charger.answer("Rejected")
    assert not await task
    for kwh in (103, 102.5):
        cp.on_meter_values(1, [_reading(6, kwh)], transaction_id=charger.tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await charger.hass.async_block_till_done()


async def test_readings_before_the_answer_start_a_new_order(charger):
    """Once a reading follows the report, the order goes on from that one."""
    cp = charger.cp
    task = await charger.request()
    _boot(cp)
    cp.on_meter_values(1, [_reading(5, 100.5)], transaction_id=charger.tx)
    charger.answer("Accepted")
    assert await task
    for stamp, kwh in ((12, 100.7), (4, 100.6)):
        cp.on_meter_values(1, [_reading(stamp, kwh)], transaction_id=charger.tx)
        energy = cp._metrics[(1, Session.session_energy)].value
        assert energy == pytest.approx(0.7)
    await charger.hass.async_block_till_done()


async def test_a_reboot_before_the_answer_discards_the_old_order(charger):
    """One request explains one report, so the second one is a reboot."""
    cp = charger.cp
    task = await charger.request()
    _boot(cp)
    _boot(cp)
    charger.answer("Accepted")
    assert await task
    assert not await charger.order_kept()
    cp.notify_ha.assert_awaited_once()
