"""Test sensor for ocpp integration."""

import asyncio
import copy
import websockets
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.const import ATTR_DEVICE_CLASS, STATE_OK
from homeassistant.components.sensor.const import (
    SensorDeviceClass,
    SensorStateClass,
    ATTR_STATE_CLASS,
)

from custom_components.ocpp.const import CONF_NUM_CONNECTORS, DOMAIN as OCPP_DOMAIN

from .const import (
    MOCK_CONFIG_DATA,
    CONF_CPIDS,
    MOCK_CONFIG_CP_APPEND,
    CONF_PORT,
    CONF_CPID,
)
from .charge_point_test import (
    create_configuration,
    remove_configuration,
    websocket_port,
)


async def test_sensor(hass, socket_enabled):
    """Test sensor."""

    cp_id = "CP_1_sens"
    cpid = "test_cpid_sens"
    data = copy.deepcopy(MOCK_CONFIG_DATA)
    cp_data = MOCK_CONFIG_CP_APPEND.copy()
    cp_data[CONF_CPID] = cpid
    data[CONF_CPIDS].append({cp_id: cp_data})
    data[CONF_PORT] = 0
    config_entry = MockConfigEntry(
        domain=OCPP_DOMAIN,
        data=data,
        entry_id="test_cms_sens",
        title="test_cms_sens",
        version=2,
        minor_version=0,
    )

    # start clean entry for server
    central = await create_configuration(hass, config_entry)

    # connect to websocket to trigger charger setup
    async with websockets.connect(
        f"ws://127.0.0.1:{websocket_port(central)}/{cp_id}",
        subprotocols=["ocpp1.6"],
    ) as ws:
        # Wait for setup to complete
        await asyncio.sleep(1)
        # Test reactive power sensor
        state = hass.states.get(f"sensor.{cpid}_power_reactive_import")
        assert (
            state.attributes.get(ATTR_DEVICE_CLASS) == SensorDeviceClass.REACTIVE_POWER
        )
        assert state.attributes.get(ATTR_STATE_CLASS) == SensorStateClass.MEASUREMENT
        # Test reactive energy sensor, not having own device class yet
        state = hass.states.get(f"sensor.{cpid}_energy_reactive_import_register")
        assert state.attributes.get(ATTR_DEVICE_CLASS) is None
        assert state.attributes.get(ATTR_STATE_CLASS) is None

        await ws.close()

    await remove_configuration(hass, config_entry)


async def test_sensor_entities_per_connector_created(hass, socket_enabled):
    """Create separate entities per connector when num_connectors=2."""

    cp_id = "CP_1_sens_mc"
    cpid = "test_cpid_sens_mc"

    data = copy.deepcopy(MOCK_CONFIG_DATA)
    cp_data = MOCK_CONFIG_CP_APPEND.copy()
    cp_data[CONF_CPID] = cpid
    cp_data[CONF_NUM_CONNECTORS] = 2  # ensure two connectors up front
    data[CONF_CPIDS].append({cp_id: cp_data})
    data[CONF_PORT] = 0

    config_entry = MockConfigEntry(
        domain=OCPP_DOMAIN,
        data=data,
        entry_id="test_cms_sens_mc",
        title="test_cms_sens_mc",
        version=2,
        minor_version=0,
    )

    central = await create_configuration(hass, config_entry)

    # Open a ws once to trigger platform setup; entities are created during setup_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{websocket_port(central)}/{cp_id}",
        subprotocols=["ocpp1.6"],
    ) as ws:
        # Give HA a tick to register entities
        await asyncio.sleep(0.5)

        # Per-connector entities should include <cpid> in the entity_id
        s1 = hass.states.get(f"sensor.{cpid}_connector_1_status_connector")
        s2 = hass.states.get(f"sensor.{cpid}_connector_2_status_connector")
        assert s1 is not None, "missing sensor for connector 1"
        assert s2 is not None, "missing sensor for connector 2"

        # There must not be any entity for a non-existent connector 3
        s3 = hass.states.get(f"sensor.{cpid}_connector_3_status_connector")
        assert s3 is None, "unexpected sensor for connector 3"

        # Root-level sensor still includes <cpid>
        root = hass.states.get(f"sensor.{cpid}_connectors")
        assert root is not None, "missing root-level 'connectors' sensor"

        await ws.close()

    await remove_configuration(hass, config_entry)


async def test_power_report_time_is_independent_of_energy(
    hass, socket_enabled, unused_tcp_port
):
    """Check actual HA state writes from the OCPP 1.6 handler on a local socket."""
    cp_id = "CP_meter"
    data = copy.deepcopy(MOCK_CONFIG_DATA)
    data[CONF_CPIDS].append({cp_id: {**MOCK_CONFIG_CP_APPEND, CONF_CPID: "meter"}})
    data[CONF_PORT] = unused_tcp_port
    entry = MockConfigEntry(domain=OCPP_DOMAIN, data=data, version=2, minor_version=0)
    cs = await create_configuration(hass, entry)
    power = "sensor.meter_power_active_import"

    async def report(name, stamp, value, unit):
        cp = cs.charge_points[cp_id]
        cp.on_meter_values(
            1,
            [
                {
                    "timestamp": stamp,
                    "sampled_value": [
                        {"measurand": name, "value": value, "unit": unit}
                    ],
                }
            ],
        )
        await hass.async_block_till_done()
        return hass.states.get(power)

    try:
        async with websockets.connect(
            f"ws://127.0.0.1:{unused_tcp_port}/{cp_id}", subprotocols=["ocpp1.6"]
        ):
            async with asyncio.timeout(5):
                while not hass.states.get(power) or cp_id not in cs.charge_points:
                    await asyncio.sleep(0.01)
            # Keep protocol setup local. Simulate a completed handshake.
            cs.charge_points[cp_id].status = STATE_OK
            await hass.async_block_till_done()
            first = await report(
                "Power.Active.Import", "2024-01-02T03:04:05Z", "10310", "W"
            )
            assert float(first.state) == 10.31
            assert first.attributes["unit_of_measurement"] == "kW"
            arrival = first.last_reported
            unchanged = await report(
                "Energy.Active.Import.Register", "2024-01-02T03:04:06Z", "1000", "Wh"
            )
            assert unchanged.last_reported == arrival
            assert unchanged.attributes["measured_at"] == "2024-01-02T03:04:05+00:00"
            repeated = await report(
                "Power.Active.Import", "2024-01-02T03:04:07Z", "10310", "W"
            )
            assert repeated.state == first.state
            assert repeated.last_reported > arrival
            assert repeated.attributes["measured_at"] == "2024-01-02T03:04:07+00:00"
    finally:
        await remove_configuration(hass, entry)
