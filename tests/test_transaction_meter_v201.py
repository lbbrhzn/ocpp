"""Simulated OCPP 2.0.1 TransactionEvent coverage without physical hardware."""

from datetime import datetime
import json
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.ocpp import _register_domain_services
from custom_components.ocpp.api import CentralSystem
from custom_components.ocpp.const import DOMAIN
from custom_components.ocpp.ocppv201 import InventoryReport

from .test_v201_connector_charge_state import _mk_cp


def _event(cp, seq, *, tx="T", kind="Updated", evse=1, value=100, offline=False):
    """Send a transaction event to an EVSE with a single connector."""
    timestamp = f"2025-01-01T00:00:{seq:02d}Z"
    cp.on_transaction_event(
        kind,
        timestamp,
        "MeterValuePeriodic",
        seq,
        {"transaction_id": tx},
        evse={"id": evse} if evse else None,
        offline=offline,
        meter_value=[
            {
                "timestamp": timestamp,
                "sampled_value": [
                    {
                        "measurand": "Power.Active.Import",
                        "value": value,
                        "unit_of_measure": {"unit": "W"},
                    }
                ],
            }
        ]
        if value is not None
        else [],
    )


async def test_transaction_meter_wire(hass):
    """Decode a transaction sample, including the OCPP 2.0.1 unit multiplier."""
    cp = _mk_cp(hass)
    cp._connection.send = AsyncMock()
    timestamp = "2025-01-01T00:00:00Z"
    payload = {
        "eventType": "Started",
        "timestamp": timestamp,
        "triggerReason": "CablePluggedIn",
        "seqNo": 0,
        "transactionInfo": {"transactionId": "tx-A"},
        "evse": {"id": 1, "connectorId": 1},
        "meterValue": [
            {
                "timestamp": timestamp,
                "sampledValue": [
                    {
                        "value": 11,
                        "measurand": "Power.Active.Import",
                        "unitOfMeasure": {"unit": "W", "multiplier": 3},
                    }
                ],
            }
        ],
    }
    await cp.route_message(json.dumps([2, "event", "TransactionEvent", payload]))
    cp._connection.send.assert_awaited_once()
    assert json.loads(cp._connection.send.await_args.args[0]) == [3, "event", {}]
    central = CentralSystem(hass, cp.entry)
    hass.data[DOMAIN][cp.entry.entry_id] = central
    central.charge_points[cp.id] = cp
    _register_domain_services(hass)
    result = await hass.services.async_call(
        DOMAIN,
        "get_transaction_meter_values",
        {"devid": cp.id},
        blocking=True,
        return_response=True,
    )
    cp._connection.send.assert_awaited_once()
    assert result["status"] == "available"
    assert result["transaction_id"] == "tx-A"
    assert datetime.fromisoformat(
        result["transaction_started_at"]
    ) == datetime.fromisoformat(timestamp)
    sample = result["meter_values"][0]["sampled_value"][0]
    assert sample["value"] == 11000
    assert sample["unit"] == "W"


async def test_online_transaction_meter_lifecycle(hass):
    """Reject offline events, duplicate sequence numbers, history and closing data."""
    cp = _mk_cp(hass)
    _event(cp, 0, kind="Started", offline=True)
    assert cp.get_transaction_meter_values(1)["status"] == "no_transaction"
    _event(cp, 2)
    result = cp.get_transaction_meter_values(1)
    assert result["status"] == "available"
    assert result["transaction_started_at"] is None
    _event(cp, 1, value=101)
    _event(cp, 2, value=102)
    _event(cp, 3, value=103, offline=True)
    _event(cp, 1, tx="previous", value=104)
    _event(cp, 4, tx="previous", kind="Ended", value=105)
    cp.on_meter_values(evse_id=1, meter_value=[])
    assert cp.get_transaction_meter_values(1) == result

    _event(cp, 4, tx="next", kind="Started", value=None)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"
    _event(cp, 5, tx="next")
    assert cp.get_transaction_meter_values(1)["transaction_id"] == "next"
    _event(cp, 6, tx="next", kind="Ended")
    _event(cp, 7, tx="next")
    assert cp.get_transaction_meter_values(1)["status"] == "no_transaction"


@pytest.mark.parametrize("reconnect", [False, True])
async def test_buffered_transaction_meter(hass, reconnect):
    """Preserve arrival time through inventory replay and demote old connections."""
    cp = _mk_cp(hass)
    cp._inventory = None
    cp._evse_to_global.clear()
    cp._global_to_evse.clear()
    received = datetime.fromisoformat("2025-01-01T00:00:02Z")
    with patch("custom_components.ocpp.ocppv201.datetime", wraps=datetime) as clock:
        clock.now.return_value = received
        _event(cp, 0, evse=2, kind="Started")
    if reconnect:
        cp._reset_protocol_generation_state()
    cp._inventory = InventoryReport(evse_count=2, connector_count=[2, 1])
    cp._settle_inventory_boundary()
    result = cp.get_transaction_meter_values(3)
    if reconnect:
        assert result["status"] == "no_transaction"
    else:
        assert result["status"] == "available"
        assert result["connector_id"] == 3
        assert datetime.fromisoformat(result["received_at"]) == received
    assert cp.get_transaction_meter_values(1)["status"] == "no_transaction"


async def test_no_guessed_transaction_meter(hass):
    """Do not assign unattributed samples using the sensor path's EVSE fallback."""
    cp = _mk_cp(hass)
    _event(cp, 0, kind="Started", value=None)
    _event(cp, 1, evse=None)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_suspended_transaction(hass):
    """Clear power from before suspension and preserve the session key."""
    cp = _mk_cp(hass)
    _event(cp, 0, kind="Started")
    previous = cp.get_transaction_meter_values(1)
    cp.on_transaction_event(
        "Updated",
        "2025-01-01T00:00:01Z",
        "ChargingStateChanged",
        1,
        {"transaction_id": "T", "charging_state": "SuspendedEV"},
        evse={"id": 1},
    )
    paused = cp.get_transaction_meter_values(1)
    assert paused["session_key"] == previous["session_key"]
    assert paused["status"] == "no_matching_sample"
    _event(cp, 2)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"
    cp.on_transaction_event(
        "Updated",
        "2025-01-01T00:00:03Z",
        "ChargingStateChanged",
        3,
        {"transaction_id": "T", "charging_state": "Charging"},
        evse={"id": 1},
    )
    _event(cp, 4)
    assert cp.get_transaction_meter_values(1)["status"] == "available"
