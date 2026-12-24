"""Regression coverage for parallel WebSocket test servers."""

import pytest
import websockets


@pytest.mark.parametrize(
    "setup_config_entry",
    [{"cp_id": "CP_dynamic", "cms": "cms_dynamic"}],
    indirect=True,
)
async def test_client_uses_os_assigned_port(socket_enabled, setup_config_entry, port):
    """A fixed port can pass in isolation but collide with another worker."""
    assert setup_config_entry.settings.port == 0
    assert port > 0
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/CP_dynamic", subprotocols=["ocpp1.6"]
    ) as ws:
        assert ws.remote_address[1] == port
