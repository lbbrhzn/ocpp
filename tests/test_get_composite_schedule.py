"""Read schedules through the HA action and OCPP serialization boundary."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from ocpp.messages import CallError, CallResult
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol
from websockets.protocol import State

from custom_components.ocpp import _register_domain_services
from custom_components.ocpp.api import CentralSystem
from custom_components.ocpp.const import DOMAIN, ChargerSystemSettings
from custom_components.ocpp.ocppv16 import ChargePoint as V16
from custom_components.ocpp.ocppv201 import ChargePoint as V201, InventoryReport
from custom_components.ocpp.enums import HAChargerSession, Profiles

from .const import MOCK_CONFIG_DATA

START = "2026-12-13T20:24:47.000Z"


@pytest.fixture
def station(hass):
    """Attach a charge point to HA and simulate only its transport."""
    entry = MockConfigEntry(domain=DOMAIN, data=deepcopy(MOCK_CONFIG_DATA))
    entry.add_to_hass(hass)
    central = CentralSystem(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = central
    _register_domain_services(hass)

    def attach(version=V16, identity="CP", name="garage"):
        frames = []
        conn = SimpleNamespace(
            state=State.OPEN, subprotocol="ocpp2.0.1" if version is V201 else "ocpp1.6"
        )
        settings = ChargerSystemSettings(name, 32, 60, 60, "", False, False, False)
        cp = version(identity, conn, hass, entry, central.settings, settings)
        central.cpids[name] = identity
        central.charge_points[identity] = cp

        async def send(message):
            _, key, action, payload = json.loads(message)
            frames.append((action, payload))
            if conn.reply is None:
                raise TimeoutError
            if conn.reply == "error":
                response = CallError(key, "NotSupported", "No schedules", {})
            else:
                response = CallResult(key, conn.reply)
            cp._response_queue.put_nowait(response)

        conn.send = send

        async def read(reply, **data):
            conn.reply = reply
            return await hass.services.async_call(
                DOMAIN,
                "get_composite_schedule",
                {"devid": name, **data},
                blocking=True,
                return_response=True,
            )

        return cp, read, frames

    return attach


async def test_huawei_schedule(station):
    """Replay the two periods reported by a Huawei SCharger-22KT-S0."""
    _, read, frames = station()
    result = await read(
        {
            "status": "Accepted",
            "connectorId": 1,
            "scheduleStart": START,
            "chargingSchedule": {
                "duration": 60,
                "chargingRateUnit": "W",
                "chargingSchedulePeriod": [
                    {"startPeriod": 0, "limit": 14000},
                    {"startPeriod": 1, "limit": 11040},
                ],
            },
        },
        duration=60,
        charging_rate_unit="W",
    )
    assert frames == [
        (
            "GetCompositeSchedule",
            {"connectorId": 1, "duration": 60, "chargingRateUnit": "W"},
        )
    ]
    assert result == {
        "status": "Accepted",
        "connector_id": 1,
        "reported_connector_id": 1,
        "schedule_start": START,
        "charging_schedule": {
            "duration": 60,
            "charging_rate_unit": "W",
            "charging_schedule_period": [
                {"start_period": 0, "limit": 14000},
                {"start_period": 1, "limit": 11040},
            ],
        },
    }


@pytest.mark.parametrize("target", [0, 1])
async def test_missing_connector_id(station, target):
    """An accepted schedule may omit the connector, even for a station query."""
    _, read, _ = station()
    result = await read(
        {
            "status": "Accepted",
            "scheduleStart": START,
            "chargingSchedule": {
                "duration": 60,
                "chargingRateUnit": "W",
                "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 11040}],
            },
        },
        conn_id=target,
    )
    assert result["connector_id"] == target
    assert result["reported_connector_id"] is None
    assert result["charging_schedule"]["duration"] == 60


async def test_decimal_limits_are_json_numbers(station):
    """Fractional limits parsed by the 1.6 validator must survive JSON encoding."""
    _, read, frames = station()
    result = await read(
        {
            "status": "Accepted",
            "connectorId": 0,
            "chargingSchedule": {
                "chargingRateUnit": "A",
                "minChargingRate": 6.1,
                "chargingSchedulePeriod": [
                    {"startPeriod": 0, "limit": 10.2, "numberPhases": 3}
                ],
            },
        },
        conn_id=0,
    )
    assert frames == [("GetCompositeSchedule", {"connectorId": 0, "duration": 3600})]
    assert result["reported_connector_id"] == 0
    schedule = json.loads(json.dumps(result))["charging_schedule"]
    assert schedule["min_charging_rate"] == 6.1
    assert schedule["charging_schedule_period"] == [
        {"start_period": 0, "limit": 10.2, "number_phases": 3}
    ]


async def test_evse_mapping(station):
    """Connector 3 belongs to EVSE 2 when EVSE 1 has two connectors."""
    cp, read, frames = station(V201)
    cp._wait_inventory = asyncio.Event()
    cp.on_report(
        1, START, 0, report_data=[_connector(1, 1), _connector(1, 2), _connector(2, 1)]
    )
    result = await read(
        {
            "status": "Accepted",
            "schedule": {
                "evseId": 2,
                "scheduleStart": START,
                "duration": 3600,
                "chargingRateUnit": "A",
                "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 16}],
            },
        },
        conn_id=3,
        charging_rate_unit="A",
    )
    assert frames == [
        (
            "GetCompositeSchedule",
            {"evseId": 2, "duration": 3600, "chargingRateUnit": "A"},
        )
    ]
    assert result["connector_id"] == 3
    assert result["evse_id"] == 2
    assert result["schedule_start"] == START
    assert result["charging_schedule"]["charging_schedule_period"] == [
        {"start_period": 0, "limit": 16}
    ]


async def test_rejected(station):
    """Rejection is a protocol result, even without a schedule."""
    _, read, _ = station()
    result = await read({"status": "Rejected"})
    assert result["status"] == "Rejected"
    assert result["reported_connector_id"] is None
    assert result["charging_schedule"] is None
    _, read, frames = station(V201)
    result = await read(
        {"status": "Rejected", "statusInfo": {"reasonCode": "Busy"}}, conn_id=0
    )
    assert frames == [("GetCompositeSchedule", {"evseId": 0, "duration": 3600})]
    assert result["status_info"] == {"reason_code": "Busy"}
    assert result["charging_schedule"] is None


@pytest.mark.parametrize("reply", [None, "error"])
async def test_transport_failure(station, reply):
    """Report timeouts and CALLERROR without retrying."""
    _, read, frames = station()
    with pytest.raises(HomeAssistantError, match="GetCompositeSchedule"):
        await read(reply)
    assert len(frames) == 1


@pytest.mark.parametrize(
    "data",
    [
        {"conn_id": -1},
        {"conn_id": 1.9},
        {"conn_id": False},
        {"duration": 0},
        {"duration": 2.5},
        {"charging_rate_unit": "kW"},
    ],
)
async def test_invalid_input(station, data):
    """Reject invalid inputs before sending a request."""
    _, read, frames = station()
    with pytest.raises(vol.Invalid):
        await read({}, **data)
    assert not frames


async def test_unknown_mapping_and_offline(station):
    """Do not guess an EVSE or query an offline charger."""
    cp, read, frames = station(V201)
    with pytest.raises(HomeAssistantError, match="EVSE"):
        await read({})
    cp.status = STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError):
        await read({}, conn_id=0)
    assert not frames


@pytest.mark.parametrize("version", [V16, V201])
async def test_mismatched_target(station, version):
    """A schedule for an EVSE or connector cannot stand in for the station."""
    _, read, _ = station(version)
    reply = {"status": "Accepted"}
    if version is V16:
        reply["connectorId"] = 1
    else:
        reply["schedule"] = {
            "evseId": 1,
            "scheduleStart": START,
            "duration": 60,
            "chargingRateUnit": "W",
            "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 11040}],
        }
    with pytest.raises(HomeAssistantError, match="another"):
        await read(reply, conn_id=0)


def _connector(evse_id, connector_id):
    """Build a connector entry for a NotifyReport."""
    return {
        "component": {
            "name": "Connector",
            "evse": {"id": evse_id, "connector_id": connector_id},
        },
        "variable": {"name": "AvailabilityState"},
    }


async def test_partial_inventory(station):
    """A read between report parts must not assign connector 1 to EVSE 2."""
    cp, read, frames = station(V201)
    cp._wait_inventory = asyncio.Event()
    cp.on_report(1, START, 0, report_data=[_connector(2, 1)], tbc=True)
    with pytest.raises(HomeAssistantError, match="EVSE"):
        await read({"status": "Rejected"}, conn_id=1)
    assert not frames
    await read({"status": "Rejected"}, conn_id=0)
    cp.on_report(1, START, 1, report_data=[_connector(1, 1)])
    await read({"status": "Rejected"}, conn_id=1)
    assert [payload["evseId"] for _, payload in frames] == [0, 1]


@pytest.mark.parametrize(
    ("version", "command"),
    [
        (V16, "SetChargingProfile"),
        (V201, "SetChargingProfile"),
        (V16, "RemoteStopTransaction"),
        (V201, "RequestStopTransaction"),
    ],
)
async def test_silent_read_releases_command(station, version, command):
    """Release a waiting limit or stop on timeout and ignore a late reply."""
    cp, read, _ = station(version)
    if version is V201:
        cp._inventory = InventoryReport()
    if command == "SetChargingProfile":
        cp._attr_supported_features = Profiles.SMART
        if version is V16:
            cp._rate_units = (True, True)
            cp._max_stack_level = 2
    elif version is V16:
        cp._active_tx[1] = 42
    else:
        cp._metrics[(1, HAChargerSession.transaction_id)].value = "42"
    sent = asyncio.Event()
    calls = []

    async def send(message):
        _, key, action, payload = json.loads(message)
        calls.append((key, action, payload))
        if action == "GetCompositeSchedule":
            sent.set()
            return
        # The late Rejected reply must not be attributed to the waiting command.
        cp._response_queue.put_nowait(CallResult(calls[0][0], {"status": "Rejected"}))
        cp._response_queue.put_nowait(CallResult(key, {"status": "Accepted"}))

    cp._connection.send = send
    original_timeout = cp._response_timeout
    async with asyncio.timeout(3):
        lookup = asyncio.create_task(read(None, conn_id=0))
        await sent.wait()
        pending = asyncio.create_task(
            cp.set_station_charge_rate(limit_amps=8)
            if command == "SetChargingProfile"
            else cp.stop_transaction(connector_id=1)
        )
        with pytest.raises(HomeAssistantError, match="timed out"):
            await lookup
        assert await pending
    assert [action for _, action, _ in calls] == ["GetCompositeSchedule", command]
    payload = calls[1][2]
    if command != "SetChargingProfile":
        assert payload["transactionId"] == (42 if version is V16 else "42")
    elif version is V16:
        assert payload["connectorId"] == 0
        assert (
            payload["csChargingProfiles"]["chargingProfilePurpose"]
            == "ChargePointMaxProfile"
        )
    else:
        assert payload["evseId"] == 0
        assert (
            payload["chargingProfile"]["chargingProfilePurpose"]
            == "ChargingStationMaxProfile"
        )
    assert cp._response_timeout == original_timeout


async def test_queued_read_expires_before_send(station):
    """Include the wait for the command lock and free the read slot on timeout."""
    cp, read, frames = station()
    async with asyncio.timeout(3), cp._call_lock:
        with pytest.raises(HomeAssistantError, match="timed out"):
            await read({"status": "Rejected"})
    assert not frames
    assert (await read({"status": "Rejected"}))["status"] == "Rejected"


async def test_one_pending_read_per_charger(station):
    """Reject duplicate reads through aliases and free the slot on cancellation."""
    cp, read, frames = station()
    _, other, _ = station(identity="CP2", name="driveway")
    sent = asyncio.Event()
    original_send = cp._connection.send

    async def silent(message):
        sent.set()

    cp._connection.send = silent
    lookup = asyncio.create_task(read(None))
    try:
        async with asyncio.timeout(3):
            await sent.wait()
            with pytest.raises(HomeAssistantError, match="already in progress"):
                await read(None, devid="CP", conn_id=0)
            assert (await other({"status": "Rejected"}))["status"] == "Rejected"
    finally:
        lookup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lookup
    cp._connection.send = original_send
    assert (await read({"status": "Rejected"}))["status"] == "Rejected"
    assert len(frames) == 1
