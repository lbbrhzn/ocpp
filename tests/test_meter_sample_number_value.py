"""MeterValues from chargers that send ``sampledValue.value`` as a JSON number (#2289)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from ocpp.charge_point import ChargePoint as LibCP
from ocpp.messages import Call, validate_payload
from websockets.protocol import State

from custom_components.ocpp.chargepoint import (
    ChargePoint,
    CentralSystemSettings,
    ChargerSystemSettings,
    OcppVersion,
)


def _charge_point(hass, version):
    central = CentralSystemSettings(
        csid="cs",
        host="127.0.0.1",
        port=9999,
        subprotocols=["ocpp1.6"],
        ssl=False,
        ssl_certfile_path="",
        ssl_keyfile_path="",
        websocket_close_timeout=1,
        websocket_ping_interval=0.1,
        websocket_ping_timeout=0.1,
        websocket_ping_tries=0,
    )
    charger = ChargerSystemSettings(
        cpid="test_cpid",
        max_current=32.0,
        idle_interval=60,
        meter_interval=60,
        monitored_variables="",
        monitored_variables_autoconfig=False,
        skip_schema_validation=False,
        force_smart_charging=False,
    )
    conn = SimpleNamespace(state=State.OPEN, close=lambda: None)
    return ChargePoint(
        "CP_ID",
        conn,
        version,
        hass,
        SimpleNamespace(entry_id="e1", data={}),
        central,
        charger,
    )


def _meter_values(value):
    return Call(
        unique_id="1",
        action="MeterValues",
        payload={
            "connectorId": 1,
            "transactionId": 7,
            "meterValue": [
                {
                    "timestamp": "2026-12-08T10:00:00Z",
                    "sampledValue": [
                        {
                            "value": value,
                            "context": "Sample.Periodic",
                            "measurand": "Energy.Active.Import.Register",
                            "unit": "kWh",
                        },
                        {"value": "224.4", "measurand": "Voltage", "unit": "V"},
                    ],
                }
            ],
        },
    )


async def _handled_with_library_validation(cp, msg, version):
    """Run the charge point's _handle_call over the library's schema check."""
    seen = {}

    async def library_call(self, message):
        validate_payload(message, version)
        seen["payload"] = message.payload

    with patch.object(LibCP, "_handle_call", library_call, create=True):
        await cp._handle_call(msg)
    return seen["payload"]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [952.46698, 3, 0.0])
async def test_v16_numeric_sample_value_passes_schema_validation(hass, value):
    """A JSON number becomes a string the schema accepts."""
    cp = _charge_point(hass, OcppVersion.V16)
    payload = await _handled_with_library_validation(cp, _meter_values(value), "1.6")
    samples = payload["meterValue"][0]["sampledValue"]
    assert samples[0]["value"] == str(value)
    assert samples[1]["value"] == "224.4"


@pytest.mark.asyncio
async def test_v16_string_sample_value_is_unchanged(hass):
    """A spec-compliant string value passes through untouched."""
    cp = _charge_point(hass, OcppVersion.V16)
    payload = await _handled_with_library_validation(cp, _meter_values("12.5"), "1.6")
    assert payload["meterValue"][0]["sampledValue"][0]["value"] == "12.5"


@pytest.mark.asyncio
async def test_v16_boolean_sample_value_is_not_coerced(hass):
    """A boolean is not a number: leave it for the schema to reject."""
    cp = _charge_point(hass, OcppVersion.V16)
    msg = _meter_values(True)
    with patch.object(LibCP, "_handle_call", create=True):
        await cp._handle_call(msg)
    assert msg.payload["meterValue"][0]["sampledValue"][0]["value"] is True


@pytest.mark.asyncio
async def test_v201_numeric_value_is_left_alone(hass):
    """OCPP 2.0.1 types the value as a number; it must not become a string."""
    cp = _charge_point(hass, OcppVersion.V201)
    msg = _meter_values(952.46698)
    with patch.object(LibCP, "_handle_call", create=True):
        await cp._handle_call(msg)
    assert msg.payload["meterValue"][0]["sampledValue"][0]["value"] == 952.46698


@pytest.mark.asyncio
async def test_v16_malformed_meter_values_are_left_for_the_schema(hass):
    """Odd structures are not touched or crashed on."""
    cp = _charge_point(hass, OcppVersion.V16)
    for payload in (
        {"connectorId": 1, "meterValue": "x"},
        {
            "connectorId": 1,
            "meterValue": [None, {"sampledValue": 3}, {"sampledValue": [5]}],
        },
    ):
        msg = Call(unique_id="1", action="MeterValues", payload=payload)
        with patch.object(LibCP, "_handle_call", create=True):
            await cp._handle_call(msg)
        assert msg.payload == payload
