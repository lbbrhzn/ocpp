"""Test HTTP Basic authentication of chargers (OCPP Security Profile 1 and 2)."""

import asyncio
import base64
import contextlib
import logging
from unittest.mock import patch

import pytest
import websockets
from pytest_homeassistant_custom_component.common import MockConfigEntry
from websockets.exceptions import InvalidStatus
from websockets.headers import build_authorization_basic
from websockets.protocol import State

from custom_components.ocpp import async_setup_entry
from custom_components.ocpp.const import CONF_AUTHORIZATION_KEY, CONF_CPIDS, DOMAIN

from .const import MOCK_CONFIG_DATA
from .test_charge_point_v16 import ChargePoint, wait_ready

CP_ID = "CP_auth"
KEY = "0123456789abcdef"


def config(port: int, cms: str) -> dict:
    """Return setup_config_entry parameters for a charger with a key."""
    return {
        "port": port,
        "cp_id": CP_ID,
        "cms": cms,
        "cp_settings": {CONF_AUTHORIZATION_KEY: KEY},
    }


def headers(username: str, password: str) -> dict[str, str]:
    """Return an HTTP Basic Authorization header."""
    return {"Authorization": build_authorization_basic(username, password)}


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry", [config(9470, "cms_auth_refused")], indirect=True
)
@pytest.mark.parametrize("port", [9470])
@pytest.mark.parametrize(
    "auth",
    [
        {},
        headers(CP_ID, "wrong-key"),
        headers("CP_other", KEY),
        {"Authorization": "Bearer " + KEY},
        {"Authorization": "Basic " + base64.b64encode(b"CP_auth:\xff").decode()},
    ],
    ids=["no_credentials", "wrong_key", "wrong_username", "not_basic", "not_utf8"],
)
async def test_charger_with_bad_credentials_is_refused(
    hass, socket_enabled, port, setup_config_entry, auth
):
    """Test a charger with a key cannot connect without the right credentials."""
    cs = setup_config_entry
    with pytest.raises(InvalidStatus) as err:
        async with websockets.connect(
            f"ws://127.0.0.1:{port}/{CP_ID}",
            subprotocols=["ocpp1.6"],
            additional_headers=auth,
        ):
            pass
    assert err.value.response.status_code == 401
    assert CP_ID not in cs.charge_points


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry", [config(9471, "cms_auth_accepted")], indirect=True
)
@pytest.mark.parametrize("port", [9471])
async def test_impostor_cannot_replace_authenticated_session(
    hass, socket_enabled, port, setup_config_entry
):
    """Test a connection without the key leaves the charger's session alone."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{CP_ID}",
        subprotocols=["ocpp1.6"],
        additional_headers=headers(CP_ID, KEY),
    ) as ws:
        cp = ChargePoint(f"{CP_ID}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[CP_ID])
            connection = cs.charge_points[CP_ID]._connection

            with pytest.raises(InvalidStatus):
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}/{CP_ID}", subprotocols=["ocpp1.6"]
                ):
                    pass

            assert cs.charge_points[CP_ID]._connection is connection
            assert ws.state is State.OPEN
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry", [config(9472, "cms_auth_unknown")], indirect=True
)
@pytest.mark.parametrize("port", [9472])
async def test_unconfigured_charger_needs_no_credentials(
    hass, socket_enabled, port, setup_config_entry
):
    """Test a charger that is not set up yet still connects and is discovered."""
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/CP_new", subprotocols=["ocpp1.6"]
    ) as ws:
        await ws.wait_closed()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert any(flow["context"].get("unique_id") == "CP_new" for flow in flows)


@pytest.fixture
def debug_logs(caplog):
    """Capture the integration's logs from setup onwards."""
    caplog.set_level(logging.DEBUG, logger="custom_components.ocpp")
    caplog.set_level(logging.DEBUG, logger="websockets")
    return caplog


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry", [config(9473, "cms_auth_logs")], indirect=True
)
@pytest.mark.parametrize("port", [9473])
async def test_authorization_key_is_not_logged(
    hass, debug_logs, socket_enabled, port, setup_config_entry
):
    """Test the key stays out of the setup and connection logs."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{CP_ID}",
        subprotocols=["ocpp1.6"],
        additional_headers=headers(CP_ID, KEY),
    ) as ws:
        cp = ChargePoint(f"{CP_ID}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[CP_ID])
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()
    assert "Central settings" in debug_logs.text
    assert KEY not in debug_logs.text
    # The server's websockets logger shows the handshake headers, with the Basic
    # credentials hidden (the test's own client logs what it sends, so leave it out).
    credentials = headers(CP_ID, KEY)["Authorization"].split()[1]
    server = "\n".join(
        record.getMessage()
        for record in debug_logs.records
        if not record.name.startswith("websockets.client")
    )
    assert "< Authorization: [redacted]" in server
    assert credentials not in server


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry", [config(9474, "cms_auth_strict_utf8")], indirect=True
)
@pytest.mark.parametrize("port", [9474])
async def test_strictly_decoded_password_is_refused(
    hass, socket_enabled, port, setup_config_entry, monkeypatch
):
    """Test a non-UTF-8 password gets 401, not 500, where websockets decodes strictly.

    websockets 14.1, the oldest version the manifest allows, decodes the Basic password
    as strict UTF-8, so parse_authorization_basic raises UnicodeDecodeError.
    """

    def strict(header: str):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr("custom_components.ocpp.api.parse_authorization_basic", strict)
    cs = setup_config_entry
    with pytest.raises(InvalidStatus) as err:
        async with websockets.connect(
            f"ws://127.0.0.1:{port}/{CP_ID}",
            subprotocols=["ocpp1.6"],
            additional_headers={
                "Authorization": "Basic " + base64.b64encode(b"CP_auth:\xff").decode()
            },
        ):
            pass
    assert err.value.response.status_code == 401
    assert CP_ID not in cs.charge_points


async def test_entry_setup_without_yaml_keeps_key_out_of_logs(hass, caplog):
    """Even a failed first setup must keep the charger's key private."""
    data = MOCK_CONFIG_DATA.copy()
    data[CONF_CPIDS] = [{CP_ID: {CONF_AUTHORIZATION_KEY: KEY}}]
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    assert DOMAIN not in hass.data
    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.ocpp"),
        patch(
            "custom_components.ocpp.CentralSystem.create",
            side_effect=OSError("offline"),
        ),
        pytest.raises(OSError, match="offline"),
    ):
        await async_setup_entry(hass, entry)
    assert KEY not in caplog.text
