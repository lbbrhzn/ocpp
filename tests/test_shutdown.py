"""Test that the server stops listening when Home Assistant stops."""

import asyncio

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
import pytest
import websockets
from websockets.exceptions import ConnectionClosed

from custom_components.ocpp.api import CentralSystem


@pytest.mark.parametrize(
    "setup_config_entry",
    [{"cp_id": "CP_stop", "cms": "cms_stop"}],
    indirect=True,
)
async def test_reconnect_is_refused_once_home_assistant_stops(
    hass: HomeAssistant, socket_enabled, setup_config_entry: CentralSystem, port: int
):
    """Close the charger's session and refuse its reconnect during shutdown.

    An accepted connection whose handshake is never answered leaves some
    chargers offline for good (#2322); they retry a refused one.
    """
    uri = f"ws://127.0.0.1:{port}/CP_stop"
    async with asyncio.timeout(10):
        async with websockets.connect(uri, subprotocols=["ocpp1.6"]) as ws:
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)

            with pytest.raises(ConnectionClosed) as closed:
                while True:
                    await ws.recv()
            assert closed.value.rcvd.code == 1001

            with pytest.raises(ConnectionRefusedError):
                await asyncio.open_connection("127.0.0.1", port)

        await hass.async_block_till_done()


@pytest.mark.parametrize(
    "setup_config_entry",
    [{"cp_id": "CP_reload", "cms": "cms_reload"}],
    indirect=True,
)
async def test_reload_leaves_one_stop_listener(
    hass: HomeAssistant, socket_enabled, setup_config_entry: CentralSystem
):
    """Drop the old server's stop listener when the entry reloads."""
    before = hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STOP]

    assert await hass.config_entries.async_reload("cms_reload")
    await hass.async_block_till_done()

    assert hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STOP] == before
