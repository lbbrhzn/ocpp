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
from custom_components.ocpp.ocppv201 import ChargePoint as V201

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

    def attach(version=V16):
        frames = []
        conn = SimpleNamespace(
            state=State.OPEN, subprotocol="ocpp2.0.1" if version is V201 else "ocpp1.6"
        )
        settings = ChargerSystemSettings("garage", 32, 60, 60, "", False, False, False)
        cp = version("CP", conn, hass, entry, central.settings, settings)
        central.cpids["garage"] = "CP"
        central.charge_points["CP"] = cp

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
                {"devid": "garage", **data},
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
