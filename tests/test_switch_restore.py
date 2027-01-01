"""Switches keep their last reported state across a Home Assistant restart."""

import asyncio
import contextlib

import pytest
import websockets
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import State
from ocpp.v16 import call
from ocpp.v16.enums import ChargePointErrorCode, ChargePointStatus
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.ocpp.api import CentralSystem
from custom_components.ocpp.const import DOMAIN
from custom_components.ocpp.switch import SWITCHES, ChargePointSwitch

from .charge_point_test import (
    create_configuration,
    remove_configuration,
    websocket_port,
)
from .const import MOCK_CONFIG_CP_APPEND, MOCK_CONFIG_DATA
from .test_charge_point_v16 import ChargePoint, wait_ready

CPID = MOCK_CONFIG_CP_APPEND["cpid"]
CHARGE_CONTROL = f"switch.{CPID}_charge_control"
AVAILABILITY = f"switch.{CPID}_availability"


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"is_on": True}, STATE_ON),
        ({"is_on": False}, STATE_OFF),
        ({"is_on": None}, STATE_OFF),
        ({}, STATE_OFF),
    ],
    ids=["on", "off", "unknown", "missing"],
)
async def test_restored_until_charger_reports(hass, socket_enabled, stored, expected):
    """A silent reconnect shows the restored state; a status then replaces it."""
    cp_id = "CP_restore"
    # The charger was offline at shutdown, so the state itself says nothing.
    mock_restore_cache_with_extra_data(
        hass,
        [
            (State(CHARGE_CONTROL, STATE_UNAVAILABLE), stored),
            (State(AVAILABILITY, STATE_UNAVAILABLE), stored),
        ],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **MOCK_CONFIG_DATA,
            "port": 0,
            "cpids": [{cp_id: {**MOCK_CONFIG_CP_APPEND}}],
        },
        entry_id="cms_restore",
        title="cms_restore",
        version=2,
        minor_version=0,
    )
    central = await create_configuration(hass, entry)

    async def until(entity_id: str, state: str) -> None:
        async with asyncio.timeout(5):
            while hass.states.get(entity_id).state != state:
                await asyncio.sleep(0.05)

    try:
        async with websockets.connect(
            f"ws://127.0.0.1:{websocket_port(central)}/{cp_id}",
            subprotocols=["ocpp1.6"],
        ) as ws:
            charger = ChargePoint(f"{cp_id}_client", ws)
            task = asyncio.create_task(charger.start())
            try:
                await charger.send_boot_notification()
                await wait_ready(central.charge_points[cp_id])
                await hass.async_block_till_done()
                await until(CHARGE_CONTROL, expected)
                await until(AVAILABILITY, expected)
                attrs = hass.states.get(CHARGE_CONTROL).attributes
                assert attrs["devid"] == CPID
                assert attrs["conn_id"] == 1
                assert attrs["transaction_id"] is None
                assert attrs["charger_generation"] == central.charger_generation(CPID)

                # A second boot can arrive without a status change or reconnect.
                generation = attrs["charger_generation"]
                await charger.send_boot_notification()
                await hass.async_block_till_done()
                assert central.charger_generation(CPID) == generation + 1
                published = hass.states.get(CHARGE_CONTROL)
                assert published.attributes["charger_generation"] == generation + 1
                assert published.state == expected

                for status, state in (
                    (ChargePointStatus.suspended_ev, STATE_ON),
                    (ChargePointStatus.finishing, STATE_OFF),
                ):
                    await charger.call(
                        call.StatusNotification(
                            connector_id=1,
                            error_code=ChargePointErrorCode.no_error,
                            status=status,
                        )
                    )
                    await until(CHARGE_CONTROL, state)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
    finally:
        await remove_configuration(hass, entry)


async def test_only_reported_states_are_stored(hass, monkeypatch):
    """The fallback shown without a status is never stored as a reported state."""
    central = CentralSystem(
        hass, MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG_DATA.copy())
    )
    description = next(desc for desc in SWITCHES if desc.key == "charge_control")
    switch = ChargePointSwitch(
        central, CPID, description, connector_id=1, flatten_single=True
    )
    status = None
    monkeypatch.setattr(central, "get_metric", lambda *_: status)

    assert switch.is_on is False
    assert switch.extra_restore_state_data.as_dict() == {"is_on": None}

    status = ChargePointStatus.suspended_ev.value
    assert switch.is_on is True
    assert switch.extra_restore_state_data.as_dict() == {"is_on": True}

    # Losing the status again must not turn a running session off.
    status = None
    assert switch.is_on is True
