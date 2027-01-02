"""Verify the per-charger connection availability policy with synthetic I/O."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ocpp.v16 import call as call16
from ocpp.v201 import call as call201
from pytest_homeassistant_custom_component.common import MockConfigEntry
from websockets.protocol import State

from custom_components.ocpp.api import CentralSystem
from custom_components.ocpp.const import (
    CONF_AUTO_ENABLE_ON_CONNECT,
    CONF_CPIDS,
    DOMAIN,
    ChargerSystemSettings,
    settings_from_config,
)

from .const import MOCK_CONFIG_CP_APPEND, MOCK_CONFIG_CS


@pytest.mark.parametrize(
    ("subprotocol", "expected_auto"),
    [
        ("ocpp1.6", call16.ChangeAvailability(0, "Operative")),
        ("ocpp2.0.1", call201.ChangeAvailability("Operative")),
        ("ocpp2.1", call201.ChangeAvailability("Operative")),
    ],
)
@pytest.mark.parametrize("configured", [None, True, False])
async def test_connect_availability_policy(
    hass, monkeypatch, subprotocol, expected_auto, configured
):
    """Initial setup and reconnect respect the option; manual changes still work."""
    data = dict(MOCK_CONFIG_CP_APPEND)
    if configured is not None:
        data[CONF_AUTO_ENABLE_ON_CONNECT] = configured
    entry = MockConfigEntry(
        domain=DOMAIN, data={**MOCK_CONFIG_CS, CONF_CPIDS: [{"CP_A": data}]}
    )
    central = CentralSystem(hass, entry)
    settings = settings_from_config(ChargerSystemSettings, data)
    connection = SimpleNamespace(state=State.OPEN, subprotocol=subprotocol)
    charger = central._build_charge_point("CP_A", connection, settings)
    central.charge_points[charger.id] = charger
    hass.data[DOMAIN][entry.entry_id] = central

    requests = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    monkeypatch.setattr(charger, "call", requests)
    monkeypatch.setattr(charger, "fetch_supported_features", AsyncMock())
    monkeypatch.setattr(charger, "get_number_of_connectors", AsyncMock(return_value=1))
    monkeypatch.setattr(charger, "get_heartbeat_interval", AsyncMock())
    monkeypatch.setattr(charger, "get_supported_measurands", AsyncMock(return_value=""))
    standard_configuration = AsyncMock()
    monkeypatch.setattr(charger, "set_standard_configuration", standard_configuration)
    monkeypatch.setattr(charger, "update", AsyncMock())
    monkeypatch.setattr(charger, "_stop_session", AsyncMock())

    async def run_setup_on_reconnect(tasks):
        # Model the replacement transport reaching post-connect setup without
        # starting the receive loop or running a real WebSocket.
        for task in tasks:
            task.close()
        await charger.post_connect()

    monkeypatch.setattr(charger, "run", run_setup_on_reconnect)
    await charger.post_connect()
    assert charger.post_connect_success
    expected_initial = [] if configured is False else [expected_auto]
    assert [call.args[0] for call in requests.await_args_list] == expected_initial

    replacement = SimpleNamespace(state=State.OPEN, subprotocol=subprotocol)
    await charger.reconnect(replacement)
    assert charger._connection is replacement
    assert standard_configuration.await_count == 2
    assert [call.args[0] for call in requests.await_args_list] == expected_initial * 2

    requests.reset_mock()
    await charger.set_availability(state=True)
    requests.assert_awaited_once_with(expected_auto)
    await hass.async_block_till_done()
