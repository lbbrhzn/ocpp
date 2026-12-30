"""Source time and selective sensor reporting with local OCPP 1.6 messages."""

from unittest.mock import AsyncMock, Mock

from homeassistant.helpers.dispatcher import async_dispatcher_send
import pytest

from custom_components.ocpp.const import DATA_UPDATED
from custom_components.ocpp.sensor import ChargePointMetric, OcppSensorDescription
from .test_v16_single_connector_session_sensors import _central
from .test_v16_transaction_identity import _mk_cp, _settle

FIRST = "2024-01-02T03:04:05+00:00"
SECOND = "2024-01-02T03:04:06+00:00"
POWER = "Power.Active.Import"
CURRENT = "Current.Import"


def send(cp, name, stamp, values, connector=1, unit="A"):
    """Pass one decoded OCPP 1.6 time group to the real handler."""
    samples = [
        dict(
            measurand=name,
            value=value,
            unit=unit,
            **({"phase": phase} if phase else {}),
        )
        for phase, value in values.items()
    ]
    cp.on_meter_values(connector, [{"timestamp": stamp, "sampled_value": samples}])


async def test_reports_only_when_meter_reading_or_availability_changes(hass):
    """An energy or sibling report must not refresh power."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cs = _central(hass, cp)
    cp.settings.cpid = "ok"
    entity = ChargePointMetric(
        hass, cs, "ok", OcppSensorDescription(key="power", metric=POWER), 1
    )
    entity.hass = hass
    entity.async_get_last_sensor_data = AsyncMock(return_value=None)
    update = entity.async_schedule_update_ha_state = Mock()
    await entity.async_added_to_hass()
    update.reset_mock()

    async def dispatch():
        async_dispatcher_send(hass, DATA_UPDATED, {entity.entity_id})
        await hass.async_block_till_done()

    send(cp, POWER, FIRST, {None: "10310"}, unit="W")
    update.assert_called_once_with(False)
    await dispatch()
    assert entity.native_value == 10.31
    assert entity.extra_state_attributes["measured_at"] == FIRST
    update.assert_called_once()
    update.reset_mock()
    send(cp, "Energy.Active.Import.Register", SECOND, {None: "5000"}, unit="Wh")
    send(cp, POWER, SECOND, {None: "15"}, connector=2, unit="W")
    await dispatch()
    update.assert_not_called()
    assert entity.extra_state_attributes["measured_at"] == FIRST

    send(cp, POWER, SECOND, {None: "10310"}, unit="W")
    await dispatch()
    update.assert_called_once()
    assert entity.extra_state_attributes["measured_at"] == SECOND
    update.reset_mock()
    cs.get_available = Mock(return_value=not entity.available)
    await dispatch()
    update.assert_called_once()
    cp._zero_flow_measurands(1)
    assert entity.native_value == 0
    assert "measured_at" not in entity.extra_state_attributes
    entity._call_on_remove_callbacks()


@pytest.mark.parametrize(
    "name,unit,suffix",
    [
        (CURRENT, "A", ""),
        ("Current.Offered", "A", ""),
        ("Voltage", "V", "-N"),
        (POWER, "W", ""),
    ],
)
async def test_phase_membership(hass, name, unit, suffix):
    """A later group cannot inherit missing phases."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    send(cp, name, FIRST, {f"L{i}{suffix}": "8" for i in (1, 2, 3)}, unit=unit)
    send(cp, name, SECOND, {f"L{i}{suffix}": "7" for i in (1, 3)}, unit=unit)
    attrs = cp._metrics[(1, name)].extra_attr
    assert attrs["measured_at"] == SECOND
    assert attrs["L1" + suffix] == attrs["L3" + suffix] == 7
    assert "L2" + suffix not in attrs
    send(cp, name, SECOND, {None: "8"}, unit=unit)
    assert "L1" + suffix not in attrs
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "stamp,value",
    [(None, "10"), ("bad", "10"), ("2099-01-01T00:00:00Z", "10"), (SECOND, "bad")],
)
async def test_undated_replacement(hass, stamp, value):
    """Invalid replacement data must not borrow a valid timestamp."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    send(cp, CURRENT, FIRST, {None: "10"})
    send(cp, CURRENT, stamp, {None: value})
    assert "measured_at" not in cp._metrics[(1, CURRENT)].extra_attr
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "name,unit",
    [(POWER, "W"), (CURRENT, "A"), ("Voltage", "V"), ("Current.Offered", "A")],
)
async def test_direct_push_and_cleanup(hass, name, unit):
    """Only the live connector can wake its coordinator, and removal unsubscribes."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cs = _central(hass, cp)
    cp.settings.cpid = "ok"
    entity = ChargePointMetric(
        hass, cs, "ok", OcppSensorDescription(key="metric", metric=name), 1
    )
    entity.hass = hass
    entity.async_get_last_sensor_data = AsyncMock(return_value=None)
    update = entity.async_schedule_update_ha_state = Mock()
    await entity.async_added_to_hass()
    update.reset_mock()
    send(cp, name, FIRST, {None: "8"}, connector=2, unit=unit)
    update.assert_not_called()
    send(cp, name, FIRST, {None: "8"}, unit=unit)
    update.assert_called_once_with(False)
    update.reset_mock()
    send(cp, name, FIRST, {None: "8"}, unit=unit)
    update.assert_not_called()
    replacement = _mk_cp(hass)
    await _settle(hass, replacement)
    replacement.settings.cpid = "ok"
    cs.charge_points["CP_OK"] = replacement
    send(cp, name, SECOND, {None: "9"}, unit=unit)
    update.assert_not_called()
    send(replacement, name, SECOND, {None: "8"}, unit=unit)
    update.assert_called_once_with(False)
    entity._call_on_remove_callbacks()
    update.reset_mock()
    send(replacement, name, SECOND, {None: "9"}, unit=unit)
    update.assert_not_called()
    await hass.async_block_till_done()


async def test_protocol_change_preserves_201_reporting(hass):
    """Existing entities must follow the negotiated protocol on reconnect."""
    from .test_v201_connector_charge_state import _mk_cp as make_v201

    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cs = _central(hass, cp)
    cp.settings.cpid = "ok"
    entity = ChargePointMetric(
        hass, cs, "ok", OcppSensorDescription(key="power", metric=POWER), 1
    )
    entity.hass = hass
    entity.async_get_last_sensor_data = AsyncMock(return_value=None)
    update = entity.async_schedule_update_ha_state = Mock()
    await entity.async_added_to_hass()
    send(cp, POWER, FIRST, {None: "1000"}, unit="W")
    await hass.async_block_till_done()
    cp201 = make_v201(hass)
    cs.charge_points["CP_OK"] = cp201
    cp201._metrics[(1, POWER)].value = 1.0
    for _ in range(2):
        update.reset_mock()
        async_dispatcher_send(hass, DATA_UPDATED, {entity.entity_id})
        await hass.async_block_till_done()
        update.assert_called_once_with(True)
    cs.charge_points["CP_OK"] = cp
    update.reset_mock()
    async_dispatcher_send(hass, DATA_UPDATED, {entity.entity_id})
    await hass.async_block_till_done()
    update.assert_called_once_with(False)
    entity._call_on_remove_callbacks()
