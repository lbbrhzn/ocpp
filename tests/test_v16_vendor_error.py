"""Vendor error codes from StatusNotification (OCPP 1.6).

OCPP 1.6 StatusNotification carries the optional vendorId and vendorErrorCode
fields. Some chargers (e.g. CTEK: errorCode OtherError, vendorErrorCode
NoPPDetected) report their real fault cause only there, so the fields are
kept on the error metric's extra_attr and shown appended to the sensor state.
"""

import asyncio
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from ocpp.v16.enums import ChargePointStatus
from pytest_homeassistant_custom_component.common import MockConfigEntry
from websockets.protocol import State

from custom_components.ocpp.const import (
    DOMAIN,
    CentralSystemSettings,
    ChargerSystemSettings,
)
from custom_components.ocpp.enums import HAChargerStatuses as cstat
from custom_components.ocpp.ocppv16 import ChargePoint
from custom_components.ocpp.sensor import ChargePointMetric, OcppSensorDescription

from .test_charge_point_core import _mk_entry_data

CP_ID = "CP_vendor_error"


def _mk_cp(hass: HomeAssistant, connectors: int = 1) -> ChargePoint:
    entry = MockConfigEntry(domain=DOMAIN, data=_mk_entry_data())
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})
    centr = CentralSystemSettings(**entry.data)
    chg = ChargerSystemSettings(
        cpid="test_cpid",
        max_current=32,
        idle_interval=60,
        meter_interval=60,
        monitored_variables="",
        monitored_variables_autoconfig=False,
        skip_schema_validation=False,
        force_smart_charging=False,
    )
    conn = SimpleNamespace(state=State.CLOSED, close=lambda: asyncio.sleep(0))
    cp = ChargePoint(CP_ID, conn, hass, entry, centr, chg)
    cp.num_connectors = connectors
    for c in range(1, connectors + 1):
        cp._init_connector_slots(c)
    return cp


async def test_status_notification_records_vendor_fields(hass: HomeAssistant):
    """VendorId and vendorErrorCode are stored on the error metric."""
    cp = _mk_cp(hass)
    cp.on_status_notification(
        connector_id=1,
        error_code="OtherError",
        status=ChargePointStatus.faulted.value,
        vendor_id="com.ctek",
        vendor_error_code="NoPPDetected",
    )
    await hass.async_block_till_done()

    attrs = cp._metrics[(1, cstat.error_code_connector)].extra_attr
    assert attrs["vendor_error_code"] == "NoPPDetected"
    assert attrs["vendor_id"] == "com.ctek"
    assert cp._metrics[(1, cstat.error_code_connector)].value == "OtherError"


async def test_status_notification_connector_zero_records_vendor_fields(
    hass: HomeAssistant,
):
    """Connector 0 keeps its error metric on the (0, ...) key."""
    cp = _mk_cp(hass)
    cp.on_status_notification(
        connector_id=0,
        error_code="OtherError",
        status=ChargePointStatus.available.value,
        vendor_id="com.ctek",
        vendor_error_code="NoPPDetected",
    )
    await hass.async_block_till_done()

    attrs = cp._metrics[(0, cstat.error_code)].extra_attr
    assert attrs["vendor_error_code"] == "NoPPDetected"
    assert attrs["vendor_id"] == "com.ctek"


async def test_status_notification_clears_vendor_fields(hass: HomeAssistant):
    """A later StatusNotification without the fields clears them again."""
    cp = _mk_cp(hass)
    cp.on_status_notification(
        connector_id=1,
        error_code="OtherError",
        status=ChargePointStatus.faulted.value,
        vendor_id="com.ctek",
        vendor_error_code="NoPPDetected",
    )
    cp.on_status_notification(
        connector_id=1,
        error_code="NoError",
        status=ChargePointStatus.available.value,
    )
    await hass.async_block_till_done()

    attrs = cp._metrics[(1, cstat.error_code_connector)].extra_attr
    assert "vendor_error_code" not in attrs
    assert "vendor_id" not in attrs
    assert cp._metrics[(1, cstat.error_code_connector)].value == "NoError"


async def test_status_notification_accepts_camel_case(hass: HomeAssistant):
    """The defensive camelCase lookup accepts the wire spelling too."""
    cp = _mk_cp(hass)
    cp.on_status_notification(
        connector_id=1,
        error_code="OtherError",
        status=ChargePointStatus.faulted.value,
        vendorId="com.ctek",
        vendorErrorCode="NoPPDetected",
    )
    await hass.async_block_till_done()

    attrs = cp._metrics[(1, cstat.error_code_connector)].extra_attr
    assert attrs["vendor_error_code"] == "NoPPDetected"
    assert attrs["vendor_id"] == "com.ctek"


class _StubCentralSystem:
    """Minimal stand-in for the measurements a sensor reads."""

    def __init__(self, value, attributes):
        self.value = value
        self.attributes = attributes

    def get_metric(self, cpid, metric, connector_id=None):
        return self.value

    def get_extra_attr(self, cpid, metric, connector_id=None):
        return self.attributes

    def get_ha_unit(self, cpid, metric, connector_id=None):
        return None


def _error_code_connector_sensor(hass, central_system, connector_id=1):
    desc = OcppSensorDescription(
        key="error_code_connector",
        name="Error Code Connector",
        metric=cstat.error_code_connector,
    )
    return ChargePointMetric(
        hass, central_system, CP_ID, desc, connector_id=connector_id
    )


async def test_vendor_error_appended_to_sensor_state(hass: HomeAssistant):
    """The sensor state shows the standard code and the vendor code."""
    cs = _StubCentralSystem("Faulted", {"vendor_error_code": "NoPPDetected"})
    sensor = _error_code_connector_sensor(hass, cs)
    assert sensor.native_value == "Faulted NoPPDetected"


async def test_sensor_state_without_vendor_code_unchanged(hass: HomeAssistant):
    """Without a vendor code the state is the plain error code."""
    cs = _StubCentralSystem("Faulted", {"vendor_error_code": None})
    sensor = _error_code_connector_sensor(hass, cs)
    assert sensor.native_value == "Faulted"
