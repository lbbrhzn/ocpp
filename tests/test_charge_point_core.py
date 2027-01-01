"""Test various chargepoint core functions/exceptions."""

import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from websockets.protocol import State

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.setup import async_setup_component

from custom_components.ocpp.chargepoint import (
    ChargePoint,
    OcppVersion,
    Metric,
    _ConnectorAwareMetrics as CAM,
    MeasurandValue,
)
from custom_components.ocpp.const import (
    DEFAULT_ENABLE_HA_NOTIFICATIONS,
    DOMAIN,
    CentralSystemSettings,
    ChargerSystemSettings,
    DEFAULT_ENERGY_UNIT,
    DEFAULT_POWER_UNIT,
    HA_ENERGY_UNIT,
    HA_POWER_UNIT,
)
from custom_components.ocpp.enums import (
    HAChargerDetails as cdet,
    HAChargerSession as csess,
)
from ocpp.messages import CallError
from ocpp.v16 import call as call16
from ocpp.charge_point import ChargePoint as LibCP
from ocpp.exceptions import NotImplementedError as OcppNotImplementedError

from .const import CONF_SSL_CERTFILE_PATH, CONF_SSL_KEYFILE_PATH


ORIGINAL_NOTIFY_HA = ChargePoint.notify_ha


# -----------------------------
# Helpers to build a CP instance
# -----------------------------
def _mk_entry_data():
    return {
        "host": "127.0.0.1",
        "port": 0,
        "csid": "cs",
        "cpids": [{"CP_A": {"cpid": "test_cpid"}}],
        "subprotocols": ["ocpp1.6"],
        "websocket_close_timeout": 5,
        "ssl": False,
        # required ping fields:
        "websocket_ping_interval": 0.0,
        "websocket_ping_timeout": 0.01,
        "websocket_ping_tries": 0,
        "ssl_certfile_path": CONF_SSL_CERTFILE_PATH,
        "ssl_keyfile_path": CONF_SSL_KEYFILE_PATH,
    }


def _mk_cp(
    hass,
    *,
    version=OcppVersion.V201,
    enable_ha_notifications=DEFAULT_ENABLE_HA_NOTIFICATIONS,
):
    entry = MockConfigEntry(domain=DOMAIN, data=_mk_entry_data())
    centr = CentralSystemSettings(**entry.data)
    chg = ChargerSystemSettings(
        cpid="test_cpid",
        max_current=32.0,
        idle_interval=60,
        meter_interval=60,
        monitored_variables="",
        monitored_variables_autoconfig=False,
        skip_schema_validation=False,
        force_smart_charging=False,
        enable_ha_notifications=enable_ha_notifications,
    )
    # Minimal fake connection
    conn = SimpleNamespace(state=State.CLOSED, close=lambda: asyncio.sleep(0))
    cp = ChargePoint("CP_A", conn, version, hass, entry, centr, chg)
    cp._metrics[(0, csess.meter_start)].value = None
    return cp


def test_connector_aware_metrics_core():
    """Test _ConnectorAwareMetrics API."""
    m = CAM()

    # set/get flat
    m["Voltage"] = Metric(230.0, "V")
    assert isinstance(m["Voltage"], Metric)
    assert m["Voltage"].value == 230.0

    # set/get per connector
    m[(2, "Voltage")] = Metric(231.0, "V")
    assert m[(2, "Voltage")].value == 231.0

    # connector mapping view
    assert isinstance(m[2], dict)
    assert "Voltage" in m[2]

    # __contains__ for tuple/int/str keys
    assert "Voltage" in m
    assert (2, "Voltage") in m
    assert 2 in m

    # type checks
    with pytest.raises(TypeError):
        m[(3, "X")] = ("not", "metric")
    with pytest.raises(TypeError):
        m[3] = Metric(1, "A")


@pytest.mark.asyncio
async def test_get_specific_response_raises_callerror(hass, monkeypatch):
    """Test _get_specific_response “unsilence” of CallError."""
    cp = _mk_cp(hass)

    async def fake_super(self, unique_id, timeout):
        # Simulate that the lib returns a CallError object
        # (which is normally "silenced" in the lib).
        return CallError(unique_id, "SomeError", "details")

    # Patch the lib's _get_specific_response so that our wrapper is hit
    monkeypatch.setattr(LibCP, "_get_specific_response", fake_super, raising=True)

    with pytest.raises(Exception) as ei:
        await cp._get_specific_response("uid-1", 1)
    assert "SomeError" in str(ei.value)


@pytest.mark.asyncio
async def test_call_waits_the_configured_response_timeout(hass, monkeypatch):
    """A request waits for the reply as long as the charger's response_timeout."""
    entry = MockConfigEntry(domain=DOMAIN, data=_mk_entry_data())
    chg = ChargerSystemSettings(
        cpid="test_cpid",
        max_current=32.0,
        idle_interval=60,
        meter_interval=60,
        monitored_variables="",
        monitored_variables_autoconfig=False,
        skip_schema_validation=False,
        force_smart_charging=False,
        response_timeout=60,
    )
    conn = SimpleNamespace(
        state=State.OPEN, close=lambda: asyncio.sleep(0), send=AsyncMock()
    )
    cp = ChargePoint(
        "CP_A",
        conn,
        OcppVersion.V16,
        hass,
        entry,
        CentralSystemSettings(**entry.data),
        chg,
    )
    waited = []

    async def no_reply(self, unique_id, timeout):
        waited.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(LibCP, "_get_specific_response", no_reply, raising=True)

    with pytest.raises(TimeoutError):
        await cp.call(call16.GetConfiguration(key=["HeartbeatInterval"]))
    assert waited == [60]


@pytest.mark.asyncio
async def test_async_update_device_info_updates_metrics_and_registry(hass):
    """Test async_update_device_info."""
    await async_setup_component(hass, "device_tracker", {})

    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="e1", title="e1")
    entry.add_to_hass(hass)
    await hass.async_block_till_done()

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

    class DummyConn:
        """Dummy connection."""

        state = None

    cp = ChargePoint(
        id="CP_ID",
        connection=DummyConn(),
        version=OcppVersion.V201,
        hass=hass,
        entry=entry,
        central=central,
        charger=charger,
    )

    await cp.async_update_device_info(
        serial="SER123",
        vendor="Acme",
        model="Model X",
        firmware_version="1.2.3",
    )

    assert cp._metrics[(0, cdet.model)].value == "Model X"
    assert cp._metrics[(0, cdet.vendor)].value == "Acme"
    assert cp._metrics[(0, cdet.firmware_version)].value == "1.2.3"
    assert cp._metrics[(0, cdet.serial)].value == "SER123"

    from homeassistant.helpers import device_registry

    dr = device_registry.async_get(hass)
    devs = dr.async_get_devices(
        identifiers={(DOMAIN, "CP_ID"), (DOMAIN, "test_cpid")},
        config_entry_id=entry.entry_id,
    )
    assert devs
    dev = devs[0]
    assert dev.manufacturer == "Acme"
    assert dev.model == "Model X"
    assert dev.sw_version == "1.2.3"


def test_get_ha_metric_prefers_exact_entity(hass):
    """Test get_ha_metric lookup logic."""
    cp = _mk_cp(hass)
    # Seed states
    hass.states.async_set("sensor.test_cpid_voltage", "n/a")
    hass.states.async_set("sensor.test_cpid_connector_1_voltage", "229.5")

    # With connector_id=1 we should resolve the child entity
    assert cp.get_ha_metric("Voltage", connector_id=1) == "229.5"
    # With connector_id=None -> root entity
    assert cp.get_ha_metric("Voltage", connector_id=None) == "n/a"


@pytest.mark.parametrize(
    ("enable_notifications", "expected_service_calls"),
    [(True, 1), (False, 0)],
)
async def test_notify_ha_respects_per_charger_preference(
    hass, enable_notifications, expected_service_calls
):
    """Test every HA notification respects its charger's preference."""
    cp = _mk_cp(hass, enable_ha_notifications=enable_notifications)
    service_call = AsyncMock()

    with patch.object(type(hass.services), "async_call", service_call):
        result = await ORIGINAL_NOTIFY_HA(cp, "Test notification")

    assert result is enable_notifications
    assert service_call.await_count == expected_service_calls


def _mv(measurand, value, phase=None, unit=None, context=None, location=None):
    return MeasurandValue(measurand, value, phase, unit, context, location)


def test_process_phases_voltage_and_current_branches(hass):
    """Test process_phases: l-l → l-n conversion, summation and unit normalization."""
    cp = _mk_cp(hass)

    # Voltage line-to-line values (should average and divide by sqrt(3))
    bucket = [
        _mv("Voltage", 400.0, phase="L1-L2", unit="V"),
        _mv("Voltage", 399.0, phase="L2-L3", unit="V"),
        _mv("Voltage", 401.0, phase="L3-L1", unit="V"),
    ]
    cp.process_phases(bucket, connector_id=1)
    v_ln = cp._metrics[(1, "Voltage")].value
    assert pytest.approx(v_ln, rel=1e-3) == (400.0 + 399.0 + 401.0) / 3 / math.sqrt(3)
    assert cp._metrics[(1, "Voltage")].unit == "V"

    # Power.Active.Import in W should become kW when aggregated
    bucket2 = [
        _mv("Power.Active.Import", 1000.0, phase="L1", unit=DEFAULT_POWER_UNIT),
        _mv("Power.Active.Import", 2000.0, phase="L2", unit=DEFAULT_POWER_UNIT),
        _mv("Power.Active.Import", 3000.0, phase="L3", unit=DEFAULT_POWER_UNIT),
    ]
    cp.process_phases(bucket2, connector_id=2)
    p_kw = cp._metrics[(2, "Power.Active.Import")].value
    assert p_kw == (1000 + 2000 + 3000) / 1000  # -> 6 kW
    assert cp._metrics[(2, "Power.Active.Import")].unit == HA_POWER_UNIT


@pytest.mark.parametrize(
    "measurand", ["Power.Active.Import", "Power.Active.Export", "Power.Offered"]
)
def test_power_without_unit_is_watts(hass, measurand):
    """Power sent without a unit is W and is published in kW (#1989)."""
    cp = _mk_cp(hass)

    cp.process_measurands(
        [[_mv(measurand, 10088.0)]], is_transaction=False, connector_id=1
    )
    assert cp._metrics[(1, measurand)].value == pytest.approx(10.088)
    assert cp._metrics[(1, measurand)].unit == HA_POWER_UNIT

    bucket = [
        _mv(measurand, 3353.0, phase="L1"),
        _mv(measurand, 3382.0, phase="L2"),
        _mv(measurand, 3319.0, phase="L3"),
    ]
    cp.process_phases(bucket, connector_id=2)
    assert cp._metrics[(2, measurand)].value == pytest.approx(10.054)
    assert cp._metrics[(2, measurand)].unit == HA_POWER_UNIT


@pytest.mark.parametrize(
    "measurand", ["Power.Active.Import", "Power.Active.Export", "Power.Offered"]
)
def test_power_with_empty_unit_is_watts(hass, measurand):
    """An empty unit counts as a missing one, for a total and per phase."""
    cp = _mk_cp(hass)

    cp.process_measurands(
        [[_mv(measurand, 10088.0, unit="")]], is_transaction=False, connector_id=1
    )
    assert cp._metrics[(1, measurand)].value == pytest.approx(10.088)
    assert cp._metrics[(1, measurand)].unit == HA_POWER_UNIT

    bucket = [
        _mv(measurand, 3353.0, phase="L1", unit=""),
        _mv(measurand, 3382.0, phase="L2", unit=""),
        _mv(measurand, 3319.0, phase="L3", unit=""),
    ]
    cp.process_phases(bucket, connector_id=2)
    assert cp._metrics[(2, measurand)].value == pytest.approx(10.054)
    assert cp._metrics[(2, measurand)].unit == HA_POWER_UNIT


@pytest.mark.parametrize("missing", [None, ""])
@pytest.mark.parametrize("kw_first", [True, False])
def test_power_phase_without_unit_uses_unit_of_other_phase(hass, missing, kw_first):
    """An idle phase without a unit doesn't change the unit of a kW phase."""
    cp = _mk_cp(hass)
    bucket = [
        _mv("Power.Active.Import", 10.0, phase="L1", unit="kW"),
        _mv("Power.Active.Import", 0.0, phase="L2", unit=missing),
    ]
    if not kw_first:
        bucket.reverse()
    cp.process_phases(bucket, connector_id=1)
    assert cp._metrics[(1, "Power.Active.Import")].value == pytest.approx(10.0)
    assert cp._metrics[(1, "Power.Active.Import")].unit == HA_POWER_UNIT

    # The kW unit isn't kept for a later message without units
    cp.process_phases(
        [_mv("Power.Active.Import", 3000.0, phase="L1", unit=missing)], connector_id=1
    )
    assert cp._metrics[(1, "Power.Active.Import")].value == pytest.approx(3.0)
    assert cp._metrics[(1, "Power.Active.Import")].unit == HA_POWER_UNIT


@pytest.mark.parametrize("missing", [None, ""])
def test_power_unitless_neutral_does_not_change_unit(hass, missing):
    """A skipped N-only sample without a unit keeps the stored kW value intact."""
    cp = _mk_cp(hass)
    cp.process_phases(
        [_mv("Power.Active.Import", 10.0, phase="L1", unit="kW")], connector_id=1
    )
    cp.process_phases(
        [_mv("Power.Active.Import", 0.0, phase="N", unit=missing)], connector_id=1
    )
    assert cp._metrics[(1, "Power.Active.Import")].value == pytest.approx(10.0)
    assert cp._metrics[(1, "Power.Active.Import")].unit == HA_POWER_UNIT


def test_power_with_explicit_kw_unit_unchanged(hass):
    """A charger that sends kW keeps its value."""
    cp = _mk_cp(hass)
    cp.process_measurands(
        [[_mv("Power.Active.Import", 10.0, unit="kW")]],
        is_transaction=False,
        connector_id=1,
    )
    assert cp._metrics[(1, "Power.Active.Import")].value == 10.0
    assert cp._metrics[(1, "Power.Active.Import")].unit == HA_POWER_UNIT


def test_get_energy_kwh_and_session_derive(hass):
    """Test get_energy_kwh + process_measurands path (EAIR Wh → kWh, derive Energy.Session)."""
    cp = _mk_cp(hass, version=OcppVersion.V201)  # != 1.6 to enable session derive

    # Starting meter (kWh)
    cp._metrics[(1, csess.meter_start)].value = 10.0
    cp._metrics[(1, csess.meter_start)].unit = HA_ENERGY_UNIT

    # Send EAIR in Wh (should normalize to kWh)
    mv = _mv(
        "Energy.Active.Import.Register", 10500.0, unit=DEFAULT_ENERGY_UNIT
    )  # 10.5 kWh
    cp.process_measurands([[mv]], is_transaction=True, connector_id=1)

    # EAIR normalized
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 10.5
    assert cp._metrics[(1, "Energy.Active.Import.Register")].unit == HA_ENERGY_UNIT

    # Session energy derived = EAIR - meter_start
    assert cp._metrics[(1, csess.session_energy)].value == pytest.approx(0.5, 1e-12)
    assert cp._metrics[(1, csess.session_energy)].unit == HA_ENERGY_UNIT


@pytest.mark.asyncio
async def test_handle_call_wraps_notimplementederror_and_sends(hass):
    """Test _handle_call Path: NotImplementedError → _send(...)."""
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

    cp = ChargePoint(
        "CP_ID",
        conn,
        OcppVersion.V201,
        hass,
        SimpleNamespace(entry_id="e1", data={}),
        central,
        charger,
    )

    # Patch the PARENT _handle_call to raise the OCPP NotImplementedError
    async def parent_raises(self, msg):
        raise OcppNotImplementedError("nope")

    sent = {}

    async def fake_send(payload):
        sent["payload"] = payload

    class DummyMsg:
        """Dummy message class."""

        def create_call_error(self, exc):
            """Create call error."""
            assert isinstance(exc, OcppNotImplementedError)
            return SimpleNamespace(to_json=lambda: "ERR_JSON")

    with (
        patch.object(LibCP, "_handle_call", parent_raises, create=True),
        patch.object(cp, "_send", fake_send),
    ):
        # Wrapper should CATCH the OCPP NotImplementedError and send CallError JSON
        await cp._handle_call(DummyMsg())

    assert sent.get("payload") == "ERR_JSON"


# -----------------------------
# stop() must always cancel tasks
# -----------------------------
def _mk_task():
    """Return real owned work so cancellation and settlement are exercised."""
    return asyncio.create_task(asyncio.Event().wait())


@pytest.mark.asyncio
async def test_stop_cancels_tasks_when_close_fails(hass):
    """A websocket close that raises must not skip task cancellation.

    monitor_connection lives in self.tasks and keeps pinging the connection
    forever, so leaving it running after stop() means the charge point never
    really stops.
    """
    cp = _mk_cp(hass)
    cp.tasks = [_mk_task(), _mk_task()]

    async def failing_close():
        raise OSError("close failed")

    cp._connection.state = State.OPEN
    cp._connection.close = failing_close

    # the caller still learns the close failed
    with pytest.raises(OSError):
        await cp.stop()

    assert all(task.cancelled() for task in cp.tasks), (
        "tasks must be cancelled even when the websocket close raises"
    )
    assert cp.status == STATE_UNAVAILABLE


@pytest.mark.asyncio
async def test_stop_cancels_tasks_when_close_is_cancelled(hass):
    """Cancellation of the close must not skip task cancellation either.

    CancelledError derives from BaseException, so an "except Exception" guard
    around stop() at a call site would not catch it. Only the finally block
    keeps the tasks from outliving the charge point on this path.
    """
    cp = _mk_cp(hass)
    cp.tasks = [_mk_task(), _mk_task()]

    async def cancelled_close():
        raise asyncio.CancelledError

    cp._connection.state = State.OPEN
    cp._connection.close = cancelled_close

    # cancellation is not swallowed
    with pytest.raises(asyncio.CancelledError):
        await cp.stop()

    assert all(task.cancelled() for task in cp.tasks), (
        "tasks must be cancelled even when the websocket close is cancelled"
    )
    assert cp.status == STATE_UNAVAILABLE


@pytest.mark.asyncio
async def test_stop_without_tasks_does_not_raise(hass):
    """stop() before run() has populated self.tasks must be a no-op, not a crash."""
    cp = _mk_cp(hass)
    assert cp.tasks is None  # never started

    await cp.stop()

    assert cp.status == STATE_UNAVAILABLE


@pytest.mark.asyncio
async def test_stop_closes_connection_and_cancels_tasks(hass):
    """The normal path still closes the websocket and cancels the tasks."""
    cp = _mk_cp(hass)
    cp.tasks = [_mk_task()]
    closed = []

    async def close():
        closed.append(True)

    cp._connection.state = State.OPEN
    cp._connection.close = close

    await cp.stop()

    assert closed == [True]
    assert all(task.cancelled() for task in cp.tasks)
