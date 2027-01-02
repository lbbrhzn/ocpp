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


def _charger(hass, monkeypatch, subprotocol, configured):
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

    async def skip_transport_io(tasks):
        for task in tasks:
            task.close()

    monkeypatch.setattr(charger, "run", skip_transport_io)
    return charger, requests, standard_configuration


async def _reconnect_and_complete_setup(hass, charger):
    replacement = SimpleNamespace(
        state=State.OPEN, subprotocol=charger._connection.subprotocol
    )
    await charger.reconnect(replacement)
    assert charger._connection is replacement
    charger._complete_setup()
    await hass.async_block_till_done()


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
    """Apply the policy on setup and preserve completed setup on reconnect."""
    charger, requests, standard_configuration = _charger(
        hass, monkeypatch, subprotocol, configured
    )
    charger._complete_setup()
    await hass.async_block_till_done()
    assert charger.post_connect_success
    expected_initial = [] if configured is False else [expected_auto]
    assert [call.args[0] for call in requests.await_args_list] == expected_initial

    await _reconnect_and_complete_setup(hass, charger)
    standard_configuration.assert_awaited_once()
    assert charger.post_connect_success
    assert [call.args[0] for call in requests.await_args_list] == expected_initial

    requests.reset_mock()
    await charger.set_availability(state=True)
    requests.assert_awaited_once_with(expected_auto)
    await hass.async_block_till_done()


@pytest.mark.parametrize("configured", [True, False])
async def test_reconnect_retries_incomplete_setup(hass, monkeypatch, configured):
    """An incomplete setup can finish on the replacement transport."""
    charger, requests, standard_configuration = _charger(
        hass, monkeypatch, "ocpp1.6", configured
    )
    standard_configuration.side_effect = [RuntimeError("Initial setup failed"), None]
    charger._complete_setup()
    await hass.async_block_till_done()
    standard_configuration.assert_awaited_once()
    assert not charger.post_connect_success
    requests.assert_not_awaited()

    await _reconnect_and_complete_setup(hass, charger)
    assert charger.post_connect_success
    assert standard_configuration.await_count == 2
    if configured:
        requests.assert_awaited_once_with(call16.ChangeAvailability(0, "Operative"))
    else:
        requests.assert_not_awaited()
